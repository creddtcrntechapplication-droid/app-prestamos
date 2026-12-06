"""Integration checks against an explicitly supplied, local disposable PostgreSQL.

Run: CREDDT_TEST_DATABASE_URL=... python -m pytest -q
No production credentials, customer exports or live mail are used.
"""
import ast
import os
import sys
import time
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal

import pandas as pd
import pytest
from sqlalchemy import create_engine, text, make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import creddt_finance
import creddt_sessions


def load_functions(path):
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    nodes = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom, ast.FunctionDef))]
    scope = {'__name__': 'regression_functions', '__file__': str(path), 'APP_TIMEZONE': 'America/Bogota'}
    exec(compile(ast.Module(nodes, type_ignores=[]), str(path), 'exec'), scope)
    return scope


class State(dict):
    __getattr__ = dict.__getitem__
    __setattr__ = dict.__setitem__


@pytest.fixture(scope='module')
def app():
    url = os.environ.get('CREDDT_TEST_DATABASE_URL')
    if not url:
        pytest.skip('Set CREDDT_TEST_DATABASE_URL to a disposable local PostgreSQL')
    assert make_url(url).host in ('127.0.0.1', 'localhost', '::1'), 'Never run against a remote database'
    s = load_functions(ROOT / 'web_app.py')
    s['engine'] = create_engine(url)
    s['get_config'] = lambda k, default='': {'ADMIN_PASSWORD': 'LOCAL-test-only-2026!'}.get(k, default)
    for name in ('asegurar_funcion_es_interes_libre', 'init_usuario_admin', 'asegurar_sesiones_dispositivo',
                 'asegurar_estructura_base', 'asegurar_estructura_financiera', 'asegurar_estructura_control_financiero'):
        s[name].__wrapped__()
    with s['engine'].connect() as conn:
        user = creddt_sessions.current_user(conn, 'admin')
    s['st'] = SimpleNamespace(session_state=State(auth=True, usuario='admin', rol='ADMIN',
        _creddt_auth_stamp=creddt_sessions.credential_stamp(user), _creddt_auth_expires=time.time()+3600))
    s['enviar_contrato_credito_en_segundo_plano'] = lambda *a, **kw: None
    s['BREVO_API_KEY'] = ''
    s['BREVO_FROM_EMAIL'] = ''
    s['BREVO_FROM_NAME'] = 'TEST'
    s['APP_BASE_URL'] = 'http://127.0.0.1'
    yield s
    s['engine'].dispose()


@pytest.fixture
def client(app):
    cedula = 'TEST-' + uuid.uuid4().hex
    app['guardar_cliente_db'](dict(cedula=cedula, nombres='Cliente', apellidos='Prueba', correo='',
        ciudad='', telefono='', direccion='', empresa='', fecha_nacimiento=None, cargo=''))
    return cedula


def loan(app, client, tipo='Normal', count=12):
    ok, error, row = app['crear_credito_db'](client, 1000000, count, 'Mensual', tipo, date(2026, 11, 1))
    assert ok, error
    with app['engine'].begin() as conn:
        conn.execute(text("UPDATE prestamos SET estado='Activo',contrato_aceptado=1 WHERE id=:id"), row)
    return row['id']


@pytest.mark.parametrize('kind,count', [('Normal', 12), ('Normal', 15), ('Express', 5)])
def test_create_pay_duplicate_and_reconcile(app, client, kind, count):
    key = loan(app, client, kind, count)
    operation = uuid.uuid4().hex
    result = app['registrar_pago_cuotas'](key, date(2026,12,4), cantidad_cuotas=1, enviar_correo=False, operacion_id=operation)
    assert result['ok'], result
    duplicate = app['registrar_pago_cuotas'](key, date(2026,12,4), cantidad_cuotas=1, enviar_correo=False, operacion_id=operation)
    assert not duplicate['ok']
    with app['engine'].connect() as conn:
        capital = conn.execute(text('SELECT saldo_capital FROM prestamos WHERE id=:id'), {'id':key}).scalar()
        app['creddt_ledger'].verificar(conn, key, capital)
        row = conn.execute(text('SELECT COUNT(*),SUM(valor),SUM(capital_pagado+interes_pagado) FROM pagos WHERE prestamo_id=:id'), {'id':key}).one()
        assert row[0] == 1 and row[1] == row[2]


def test_partial_payment_and_stale_form_roll_back(app, client):
    key = loan(app,client)
    with app['engine'].connect() as conn:
        quota = app['obtener_proxima_cuota'](conn,key)
    result = app['registrar_pago_cuotas'](key,date(2026,12,4),valor_pago_total=10000,enviar_correo=False,operacion_id=uuid.uuid4().hex)
    assert result['ok'] and result['parcial']
    rejected_id=uuid.uuid4().hex
    rejected=app['registrar_pago_cuotas'](key,date(2026,12,4),cantidad_cuotas=1,enviar_correo=False,
        operacion_id=rejected_id,cuota_esperada=quota[0],saldo_cuota_esperado=quota[2])
    assert not rejected['ok']
    with app['engine'].connect() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM operaciones_pago WHERE clave=:id'),{'id':rejected_id}).scalar()==0
        capital=conn.execute(text('SELECT saldo_capital FROM prestamos WHERE id=:id'),{'id':key}).scalar()
        app['creddt_ledger'].verificar(conn,key,capital)


def test_prepayment(app,client):
    key=loan(app,client)
    result=app['registrar_abono_capital'](key,date(2026,12,4),200000,enviar_correo=False,operacion_id=uuid.uuid4().hex)
    assert result['ok'],result
    with app['engine'].connect() as conn:
        capital=conn.execute(text('SELECT saldo_capital FROM prestamos WHERE id=:id'),{'id':key}).scalar()
        assert capital==Decimal('800000')
        app['creddt_ledger'].verificar(conn,key,capital)


def test_interest_only_payment(app,client):
    ok,error,row=app['crear_credito_interes_libre_db'](client,1000000,10,date(2026,11,1))
    assert ok,error
    key=row['id']
    with app['engine'].begin() as conn:
        conn.execute(text("UPDATE prestamos SET estado='Activo',contrato_aceptado=1 WHERE id=:id"),{'id':key})
    result=app['registrar_pago_interes_libre'](key,date(2026,12,1),100000,enviar_correo=False,operacion_id=uuid.uuid4().hex)
    assert result['ok'],result
    with app['engine'].connect() as conn:
        assert conn.execute(text('SELECT saldo_capital FROM prestamos WHERE id=:id'),{'id':key}).scalar()==1000000


def test_auth_revocation_and_role(app):
    with app['engine'].begin() as conn:
        user=creddt_sessions.current_user(conn,'admin')
        token,_=creddt_sessions.issue(conn,user)
        assert creddt_sessions.restore(conn,token)['usuario']=='admin'
        creddt_sessions.revoke(conn,token)
        assert creddt_sessions.restore(conn,token) is None
    with pytest.raises(PermissionError):app['require_role']('CONSULTA')


def test_concurrent_duplicate_payment(app, client):
    from concurrent.futures import ThreadPoolExecutor
    key=loan(app,client)
    operation=uuid.uuid4().hex
    def pay():
        return app['registrar_pago_cuotas'](key,date(2026,12,4),cantidad_cuotas=1,enviar_correo=False,operacion_id=operation)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:pay(),range(2)))
    assert sum(bool(r['ok']) for r in results)==1
    with app['engine'].connect() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM pagos WHERE prestamo_id=:id'),{'id':key}).scalar()==1


def test_payment_exception_rolls_back(app,client,monkeypatch):
    key=loan(app,client)
    operation=uuid.uuid4().hex
    def fail(*args):raise ValueError('Injected reconciliation failure')
    monkeypatch.setattr(app['creddt_ledger'],'verificar',fail)
    with pytest.raises(ValueError,match='Injected'):
        app['registrar_pago_cuotas'](key,date(2026,12,4),cantidad_cuotas=1,enviar_correo=False,operacion_id=operation)
    with app['engine'].connect() as conn:
        assert conn.execute(text('SELECT COUNT(*) FROM pagos WHERE prestamo_id=:id'),{'id':key}).scalar()==0
        assert conn.execute(text('SELECT COUNT(*) FROM operaciones_pago WHERE clave=:id'),{'id':operation}).scalar()==0
        assert conn.execute(text('SELECT saldo_capital FROM prestamos WHERE id=:id'),{'id':key}).scalar()==1000000


def test_readonly_user_cannot_create_credit(app,client):
    username='consulta_'+uuid.uuid4().hex
    h,salt=app['_hash_password']('LOCAL-test-only!')
    with app['engine'].begin() as conn:
        conn.execute(text("INSERT INTO usuarios(usuario,password_hash,password_salt,rol,activo) VALUES(:u,:h,:s,'CONSULTA',true)"),dict(u=username,h=h,s=salt))
        user=creddt_sessions.current_user(conn,username)
    state=app['st'].session_state
    previous=dict(state)
    try:
        state.update(usuario=username,rol='CONSULTA',_creddt_auth_stamp=creddt_sessions.credential_stamp(user))
        with pytest.raises(PermissionError):loan(app,client)
    finally:
        state.clear();state.update(previous)


def test_ui_login_detail_simulation_and_report(app,monkeypatch):
    from streamlit.testing.v1 import AppTest
    import creddt_cookie
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv('DATABASE_URL',os.environ['CREDDT_TEST_DATABASE_URL'])
    monkeypatch.setenv('DATABASE_SSLMODE','disable')
    monkeypatch.setenv('ENABLE_AUTOMATIC_REMINDERS','false')
    monkeypatch.setattr(creddt_cookie,'browser',lambda:None)
    ui=AppTest.from_file(str(ROOT/'web_app.py'),default_timeout=60).run()
    assert not ui.exception
    next(x for x in ui.text_input if x.label=='Usuario').set_value('admin')
    next(x for x in ui.text_input if x.label=='Contraseña').set_value('LOCAL-test-only-2026!')
    next(x for x in ui.button if x.label=='Ingresar').click().run()
    assert not ui.exception
    assert ui.session_state['auth']
    ui.session_state['menu_activo']='📄 Detalle por crédito'
    ui.run()
    assert not ui.exception
    chooser=next(x for x in ui.selectbox if x.label=='Buscar crédito por número o cliente')
    chooser.set_value(chooser.options[0].split(' — ',1)[0]).run()
    assert not ui.exception
    assert len(ui.expander)>=1
    ui.session_state['menu_activo']='🧮 Simulador'
    ui.run()
    ui.number_input(key='monto_normal').set_value(2000000).run()
    assert not ui.exception
    assert any('2.000.000' in str(x.value) for x in ui.metric)
    ui.session_state['menu_activo']='🗂️ Cartera por cliente'
    ui.run()
    assert not ui.exception


def test_optimized_balances_equal_previous_query(app):
    baseline=os.environ.get('CREDDT_BASELINE_FILE')
    if not baseline:pytest.skip('Set CREDDT_BASELINE_FILE to compare the previous query')
    old=load_functions(baseline)
    old['engine']=app['engine']
    pd.testing.assert_frame_equal(old['load_estado'].__wrapped__(),app['load_estado'].__wrapped__())


@pytest.mark.parametrize('capital,count', [(1000000,12),(1000000,15),(250001,12)])
def test_financial_plan_conserves_money(capital,count):
    quote=creddt_finance.cotizar_normal(capital,count)
    plan=creddt_finance.plan_imputacion_fija(capital,count,quote['cuota'])
    assert sum(x['capital'] for x in plan)==capital
    assert sum(x['total'] for x in plan)==quote['total']
    for row in plan:assert row['capital']+row['interes']==row['total']


@pytest.mark.parametrize('bad', ['NaN','Infinity','-Infinity','abc'])
def test_non_finite_values_rejected(bad):
    with pytest.raises(ValueError):creddt_finance.decimal_finito(bad)
