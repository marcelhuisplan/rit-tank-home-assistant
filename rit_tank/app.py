from __future__ import annotations

import base64
import daily
import sys
import csv
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from functools import wraps
import hashlib
import html
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import textwrap
import urllib.error
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse, quote, urlencode
from zoneinfo import ZoneInfo

DATA_DIR = Path('/data')
DB_PATH = DATA_DIR / 'rit_tank.db'
OPTIONS_PATH = DATA_DIR / 'options.json'
PORT = 8099
DB_LOCK = threading.RLock()
ADMINISTRATION_LOCK = threading.RLock()
RESET_TOKENS: dict[str, tuple[str, float]] = {}


def administration_serialized(function):
    """Keep complete HTTP operations and GPS processing on one side of a reset."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with ADMINISTRATION_LOCK:
            return function(*args, **kwargs)
    return wrapped

APP_VERSION = '34.12'
SESSION_COOKIE = 'rit_tank_session'
LOGIN_LOCK = threading.RLock()
BACKUP_LOCK = threading.Lock()
LOGIN_FAILURES: dict[str, list[float]] = {}

DEFAULT_OPTIONS = {
    'vehicle_name': 'Mijn auto',
    'fuel_type': 'Benzine',
    'currency': '€',
    'timezone': 'Europe/Amsterdam',
    'entity_prefix': 'auto',
    'initial_odometer': 0,
    'km_reimbursement_rate': 0.25,
    'google_places_api_key': '',
    'places_radius_m': 1800,
    'places_max_results': 8,
    'standalone_enabled': False,
    'standalone_password': '',
    'standalone_session_days': 30,
    'google_drive_enabled': False,
    'google_drive_folder_id': '',
    'google_drive_service_account_json': '',
    'google_drive_oauth_json': '',
    'backup_encryption_password': '',
    'backup_hour': 3,
    'backup_retention_days': 30,
}


def load_options() -> dict[str, Any]:
    opts = dict(DEFAULT_OPTIONS)
    try:
        if OPTIONS_PATH.exists():
            raw = json.loads(OPTIONS_PATH.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                opts.update(raw)
    except Exception:
        pass
    return opts


def option_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() in {'1', 'true', 'yes', 'on'}


def standalone_config() -> dict[str, Any]:
    opts = load_options()
    password = str(opts.get('standalone_password') or '')
    try:
        days = max(1, min(90, int(opts.get('standalone_session_days') or 30)))
    except Exception:
        days = 30
    enabled = option_bool(opts.get('standalone_enabled'))
    return {
        'enabled': enabled,
        'ready': enabled and len(password) >= 12,
        'password': password,
        'session_days': days,
    }


def _session_key() -> bytes:
    path = DATA_DIR / 'standalone_session.key'
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with LOGIN_LOCK:
        try:
            key = path.read_bytes()
            if len(key) >= 32:
                return key
        except Exception:
            pass
        key = secrets.token_bytes(48)
        path.write_bytes(key)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return key


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))


def make_session_token(password: str, days: int) -> str:
    now = int(time.time())
    payload = {
        'iat': now,
        'exp': now + max(1, min(90, days)) * 86400,
        'nonce': secrets.token_urlsafe(12),
        'pv': hashlib.sha256(password.encode('utf-8')).hexdigest()[:20],
    }
    encoded = _b64url_encode(json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8'))
    signature = _b64url_encode(hmac.new(_session_key(), encoded.encode('ascii'), hashlib.sha256).digest())
    return f'{encoded}.{signature}'


def verify_session_token(token: str, password: str) -> bool:
    try:
        encoded, supplied = token.split('.', 1)
        expected = _b64url_encode(hmac.new(_session_key(), encoded.encode('ascii'), hashlib.sha256).digest())
        if not hmac.compare_digest(supplied, expected):
            return False
        payload = json.loads(_b64url_decode(encoded).decode('utf-8'))
        if int(payload.get('exp') or 0) < int(time.time()):
            return False
        revision = hashlib.sha256(password.encode('utf-8')).hexdigest()[:20]
        return hmac.compare_digest(str(payload.get('pv') or ''), revision)
    except Exception:
        return False


def cookie_value(header: str, name: str) -> str:
    for part in str(header or '').split(';'):
        key, sep, value = part.strip().partition('=')
        if sep and key == name:
            return value.strip()
    return ''


def login_retry_after(client_ip: str) -> int:
    now = time.time()
    with LOGIN_LOCK:
        attempts = [stamp for stamp in LOGIN_FAILURES.get(client_ip, []) if stamp > now - 600]
        LOGIN_FAILURES[client_ip] = attempts
        if len(attempts) < 5:
            return 0
        return max(1, int(600 - (now - attempts[0])))


def record_login_failure(client_ip: str) -> None:
    with LOGIN_LOCK:
        if len(LOGIN_FAILURES) > 2048:
            cutoff = time.time() - 600
            stale = [ip for ip, stamps in LOGIN_FAILURES.items() if not any(stamp > cutoff for stamp in stamps)]
            for ip in stale:
                LOGIN_FAILURES.pop(ip, None)
        LOGIN_FAILURES.setdefault(client_ip, []).append(time.time())


def clear_login_failures(client_ip: str) -> None:
    with LOGIN_LOCK:
        LOGIN_FAILURES.pop(client_ip, None)


def tz() -> ZoneInfo:
    name = str(load_options().get('timezone') or 'Europe/Amsterdam')
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo('Europe/Amsterdam')


def now_local() -> datetime:
    return datetime.now(tz())


def iso_local(dt: datetime | None = None) -> str:
    return (dt or now_local()).replace(microsecond=0).isoformat()


@contextmanager
def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA foreign_keys=ON')
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    with DB_LOCK, db() as con:
        con.executescript('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            type TEXT NOT NULL CHECK(type IN ('odometer','fuel')),
            odometer REAL NOT NULL,
            liters REAL,
            price_per_liter REAL,
            station TEXT,
            full_tank INTEGER NOT NULL DEFAULT 0,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at, id);

        CREATE TABLE IF NOT EXISTS business_trips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','completed')),
            purpose TEXT,
            client TEXT,
            note TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_business_trips_started ON business_trips(started_at, id);

        CREATE TABLE IF NOT EXISTS trip_stops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trip_id INTEGER NOT NULL,
            sequence_no INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            odometer REAL NOT NULL,
            latitude REAL,
            longitude REAL,
            location_accuracy REAL,
            location_source TEXT,
            place_id TEXT,
            manual_label TEXT,
            note TEXT,
            event_id INTEGER,
            FOREIGN KEY(trip_id) REFERENCES business_trips(id) ON DELETE CASCADE
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_trip_stops_seq ON trip_stops(trip_id, sequence_no);
        CREATE INDEX IF NOT EXISTS idx_trip_stops_created ON trip_stops(created_at, id);

        CREATE TABLE IF NOT EXISTS declaration_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT, issue_key TEXT NOT NULL,
            trip_id INTEGER NOT NULL, title TEXT NOT NULL, decision TEXT NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            details TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at, id);

        CREATE TABLE IF NOT EXISTS known_places (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'other',
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            radius_m INTEGER NOT NULL DEFAULT 180,
            arrival_trip_type TEXT NOT NULL DEFAULT 'ask',
            unknown_departure_trip_type TEXT NOT NULL DEFAULT 'ask',
            address TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_known_places_name ON known_places(name);

        CREATE TABLE IF NOT EXISTS route_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            origin_known_place_id INTEGER,
            destination_known_place_id INTEGER,
            destination_latitude REAL NOT NULL,
            destination_longitude REAL NOT NULL,
            business_count INTEGER NOT NULL DEFAULT 0,
            private_count INTEGER NOT NULL DEFAULT 0,
            last_seen_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_route_memory_origin ON route_memory(origin_known_place_id);

        CREATE TABLE IF NOT EXISTS assistant_arrivals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at TEXT NOT NULL,
            departure_at TEXT,
            origin_known_place_id INTEGER,
            destination_known_place_id INTEGER,
            destination_latitude REAL NOT NULL,
            destination_longitude REAL NOT NULL,
            destination_accuracy REAL,
            destination_label TEXT,
            suggested_type TEXT,
            suggestion_reason TEXT,
            suggestion_confidence REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            confirmed_type TEXT,
            classification_source TEXT,
            notification_sent INTEGER NOT NULL DEFAULT 0,
            handled_at TEXT,
            odometer REAL,
            trip_id INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_assistant_arrivals_status ON assistant_arrivals(status, detected_at);

        CREATE TABLE IF NOT EXISTS assistant_state (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS distance_calibration (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vehicle TEXT NOT NULL,
            source TEXT NOT NULL UNIQUE,
            gps_km REAL NOT NULL,
            actual_km REAL NOT NULL,
            created_at TEXT NOT NULL
        );
        ''')
        receipt_archive.init_schema(con)
        oil_history.init_schema(con)
        # V2 database migration. Existing V1 data remains untouched.
        cols = {r['name'] for r in con.execute('PRAGMA table_info(events)')}
        for col, sql_type in (
            ('place_id', 'TEXT'),
            ('latitude', 'REAL'),
            ('longitude', 'REAL'),
            ('location_accuracy', 'REAL'),
            ('location_source', 'TEXT'),
            ('source_kind', 'TEXT'),
            ('business_trip_stop_id', 'INTEGER'),
            ('receipt_path', 'TEXT'),
            ('fuel_submission', 'TEXT'),
            ('receipt_archive_id', 'INTEGER'),
            ('kilometer_conflict', 'INTEGER NOT NULL DEFAULT 0'),
            ('fuel_address', 'TEXT')
        ):
            if col not in cols:
                con.execute(f'ALTER TABLE events ADD COLUMN {col} {sql_type}')

        stop_cols = {r['name'] for r in con.execute('PRAGMA table_info(trip_stops)')}
        con.execute('''CREATE TABLE IF NOT EXISTS report_addresses (
            coordinate_key TEXT PRIMARY KEY, address TEXT NOT NULL DEFAULT '',
            checked_at REAL NOT NULL, source TEXT NOT NULL DEFAULT 'PDOK / BAG'
        )''')
        for col, sql_type in (
            ('known_place_id', 'INTEGER'),
            ('segment_trip_type', 'TEXT'),
            ('segment_suggested_type', 'TEXT'),
            ('segment_suggestion_reason', 'TEXT'),
            ('segment_suggestion_confidence', 'REAL'),
            ('segment_classification_source', 'TEXT'),
            ('original_destination_latitude', 'REAL'),
            ('original_destination_longitude', 'REAL'),
            ('original_destination_address', 'TEXT'),
            ('original_destination_distance_m', 'REAL'),
            ('destination_distance_source', 'TEXT'),
            ('destination_manually_corrected', 'INTEGER DEFAULT 0'),
            ('fuel_event_id', 'INTEGER')
        ):
            if col not in stop_cols:
                con.execute(f'ALTER TABLE trip_stops ADD COLUMN {col} {sql_type}')

        con.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_trip_stops_fuel_event ON trip_stops(fuel_event_id) WHERE fuel_event_id IS NOT NULL')

        place_cols = {r['name'] for r in con.execute('PRAGMA table_info(known_places)')}
        for col, sql_type in (
            ('address', 'TEXT'),
            ('ha_zone_id', 'TEXT'),
            ('ha_zone_synced_at', 'TEXT'),
            ('ha_zone_error', 'TEXT')
        ):
            if col not in place_cols:
                con.execute(f'ALTER TABLE known_places ADD COLUMN {col} {sql_type}')

        trip_cols = {r['name'] for r in con.execute('PRAGMA table_info(business_trips)')}
        for col, sql_type in (
            ('trip_type', "TEXT NOT NULL DEFAULT 'business'"),
            ('deviating_route', 'TEXT'),
            ('private_detour_km', 'REAL NOT NULL DEFAULT 0'),
            ('modified_at', 'TEXT')
        ):
            if col not in trip_cols:
                con.execute(f'ALTER TABLE business_trips ADD COLUMN {col} {sql_type}')

        arrivals_cols = {r['name'] for r in con.execute('PRAGMA table_info(assistant_arrivals)')}
        for col, sql_type in (
            ('corrected_destination_latitude', 'REAL'),
            ('corrected_destination_longitude', 'REAL'),
            ('corrected_destination_label', 'TEXT'),
            ('corrected_destination_distance_m', 'REAL'),
            ('corrected_destination_place_id', 'TEXT'),
            ('destination_distance_source', 'TEXT'),
            ('destination_manually_corrected', 'INTEGER DEFAULT 0'),
            ('corrected_origin_latitude', 'REAL'),
            ('corrected_origin_longitude', 'REAL'),
            ('corrected_origin_label', 'TEXT'),
            ('corrected_origin_place_id', 'TEXT'),
            ('origin_manually_corrected', 'INTEGER DEFAULT 0'),
            ('corrected_route_distance_m', 'REAL')
        ):
            if col not in arrivals_cols:
                con.execute(f'ALTER TABLE assistant_arrivals ADD COLUMN {col} {sql_type}')

        opts = load_options()
        for key in ('vehicle_name', 'fuel_type', 'currency'):
            con.execute('INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)', (key, str(opts.get(key, DEFAULT_OPTIONS[key]))))
        count = con.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        initial = float(opts.get('initial_odometer') or 0)
        if count == 0 and initial > 0:
            con.execute(
                "INSERT INTO events(created_at,type,odometer,note) VALUES(?,?,?,?)",
                (iso_local(), 'odometer', initial, 'Begin-kilometerstand')
            )
        con.commit()


def reset_odometer(value: Any) -> float:
    # Physical start uses the same whole kilometres as the six odometer wheels.
    if isinstance(value, bool):
        raise ValueError('Vul de actuele kilometerstand in hele kilometers in (0 t/m 999.999 km).')
    text = str(value if value is not None else '').strip()
    if re.fullmatch(r'\d{1,3}(?:\.\d{3})+', text):
        text = text.replace('.', '')
    if not re.fullmatch(r'\d+(?:[.,]0)?', text):
        raise ValueError('Vul de actuele kilometerstand in hele kilometers in (0 t/m 999.999 km).')
    number = float(text.replace(',', '.'))
    if not math.isfinite(number) or not 0 <= number <= 999999:
        raise ValueError('Vul de actuele kilometerstand in hele kilometers in (0 t/m 999.999 km).')
    return number


def _reset_backup(con: sqlite3.Connection) -> Path:
    """Caller holds BEGIN IMMEDIATE; a second reader backs up the committed WAL."""
    root = DATA_DIR / 'administration_backups'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    directory = Path(tempfile.mkdtemp(prefix='reset_', dir=root))
    target_path = directory / 'rit_tank.db'
    target_path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(DB_PATH)) as source, closing(sqlite3.connect(target_path)) as target:
        source.backup(target)
        if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('Backup validation failed')
    return directory


def _recover_reset_receipts() -> None:
    """Recover an interrupted receipt move before HTTP/GPS threads start."""
    marker = DATA_DIR / 'administration-reset.pending'
    if not marker.exists():
        return
    name = marker.read_text(encoding='ascii')
    if not re.fullmatch(r'reset_[a-z0-9_]+', name):
        raise RuntimeError('Ongeldige reset-herstelmarkering.')
    archived = DATA_DIR / 'administration_backups' / name / 'receipts'
    with db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='administration_reset_id'").fetchone()
    committed = row is not None and row[0] == name
    if not committed and archived.exists():
        if RECEIPT_DIR.exists():
            raise RuntimeError('Herstel tankbonnen vereist controle; administratie niet gestart.')
        archived.rename(RECEIPT_DIR)
    marker.unlink()


@administration_serialized
def reset_administration(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get('confirmation') != 'RESET':
        raise ValueError('Typ exact RESET om de administratie te wissen.')
    baseline = reset_odometer(payload.get('odometer'))
    with BACKUP_LOCK, DB_LOCK:
        _recover_reset_receipts()
        try:
            with db() as con:
                con.execute('BEGIN IMMEDIATE')
                backup = _reset_backup(con)
                # The marker plus the transactional reset id also handles process crashes.
                marker = DATA_DIR / 'administration-reset.pending'
                with marker.open('x', encoding='ascii') as handle:
                    os.chmod(marker, 0o600)
                    handle.write(backup.name)
                    handle.flush()
                    os.fsync(handle.fileno())
                if RECEIPT_DIR.exists():
                    RECEIPT_DIR.rename(backup / 'receipts')
                for table in ('oil_maintenance', 'assistant_arrivals', 'trip_stops', 'business_trips', 'events',
                              'declaration_reviews', 'audit_log', 'route_memory', 'distance_calibration', 'report_addresses'):
                    con.execute(f'DELETE FROM {table}')
                # Backup status is technical state; GPS, proposals and diagnostics are old data.
                con.execute("DELETE FROM assistant_state WHERE key != 'backup_status'")
                # Existing datetime-local forms have minute precision. A first trip
                # entered immediately after reset must sort at/after this baseline.
                stamp = iso_local(now_local().replace(second=0, microsecond=0))
                for key, value in (('administration_reset_id', backup.name),
                                   ('administration_started_at', stamp),
                                   ('administration_baseline', str(baseline))):
                    con.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                                'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
                con.execute("INSERT INTO events(created_at,type,odometer,note,source_kind) "
                            "VALUES(?,'odometer',?,'Start administratie','administration_baseline')",
                            (stamp, baseline))
                audit('administration_reset', 'administration', None, {'odometer': baseline}, con=con)
                if con.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('Reset integrity check failed')
                # Context manager commits once; every earlier error rolls back.
        except Exception:
            _recover_reset_receipts()
            raise ValueError('Administratie wissen mislukt. De oude administratie is behouden. Probeer opnieuw.') from None
        # A leftover marker is harmless after commit and is recovered on next startup/reset.
        try:
            _recover_reset_receipts()
        except OSError:
            pass
        google_places._PLACE_CACHE.clear()
        google_places._GEOCODE_CACHE.clear()
    RESET_TOKENS.clear()
    odometer_control.PENDING.clear()
    try:
        publish_sensors_async()
    except Exception:
        pass  # The committed reset remains successful if HA publishing is unavailable.
    return {'ok': True, 'odometer': baseline, 'administration_km': 0}


def get_settings() -> dict[str, Any]:
    opts = load_options()
    out = {
        'vehicle_name': str(opts.get('vehicle_name') or 'Mijn auto'),
        'fuel_type': str(opts.get('fuel_type') or 'Benzine'),
        'currency': str(opts.get('currency') or '€'),
        'timezone': str(opts.get('timezone') or 'Europe/Amsterdam'),
        'entity_prefix': sanitize_prefix(str(opts.get('entity_prefix') or 'auto')),
        'km_reimbursement_rate': str(opts.get('km_reimbursement_rate', 0.25)),
        'driver_name': '',
        'tank_capacity_l': '',
        'company_name': '',
        'vehicle_make': '',
        'vehicle_model': '',
        'license_plate': '',
        'vehicle_period_from': '',
        'vehicle_period_to': '',
        'assistant_enabled': '0',
        'assistant_mode': 'assistant',
        'assistant_auto_confidence': '95',
        'distance_learning_enabled': '1',
        'assistant_location_entity': '',
        'assistant_notify_service': '',
        'assistant_sync_zones': '1',
        'assistant_unknown_stops': '1',
        'assistant_check_seconds': '10',
        'assistant_unknown_stop_minutes': '4',
        'assistant_fast_stop_seconds': '30',
        'assistant_min_trip_m': '500',
    }
    with DB_LOCK, db() as con:
        for row in con.execute('SELECT key,value FROM settings'):
            out[row['key']] = row['value']
    return out


def set_settings(payload: dict[str, Any]) -> dict[str, Any]:
    allowed = (
        'vehicle_name', 'fuel_type', 'tank_capacity_l', 'currency', 'driver_name', 'company_name',
        'vehicle_make', 'vehicle_model', 'license_plate', 'vehicle_period_from',
        'vehicle_period_to', 'assistant_enabled', 'assistant_location_entity', 'location_fallback_entity',
        'assistant_mode', 'assistant_auto_confidence', 'distance_learning_enabled',
        'assistant_notify_service', 'assistant_sync_zones', 'assistant_unknown_stops',
        'assistant_check_seconds', 'assistant_unknown_stop_minutes', 'assistant_fast_stop_seconds',
        'assistant_min_trip_m', 'km_reimbursement_rate', 'distance_warning_km', 'distance_warning_fraction'
    )
    allow_empty = {'tank_capacity_l', 'assistant_location_entity', 'assistant_notify_service', 'location_fallback_entity'}
    with DB_LOCK, db() as con:
        for key in allowed:
            if key in payload:
                value = str(payload[key]).strip()[:160]
                if key in {'distance_warning_km', 'distance_warning_fraction'}:
                    try:
                        limit = float(value.replace(',', '.'))
                    except ValueError:
                        raise ValueError('Vul een geldige afwijkingsgrens in.') from None
                    if not math.isfinite(limit) or limit < 0 or (key == 'distance_warning_fraction' and limit > 1):
                        raise ValueError('Vul een geldige afwijkingsgrens in.')
                    value = str(limit)
                if key == 'tank_capacity_l' and value:
                    capacity = to_float(value)
                    if capacity is None or not math.isfinite(capacity) or not 0 < capacity <= 1000:
                        raise ValueError('Vul een tankinhoud tussen 0 en 1.000 liter in (groter dan nul).')
                    value = str(capacity)
                if key == 'km_reimbursement_rate':
                    try:
                        rate = Decimal(value.replace(',', '.'))
                    except (InvalidOperation, ValueError):
                        raise ValueError('Vul een geldige kilometervergoeding in.') from None
                    if not rate.is_finite():
                        raise ValueError('Vul een geldige kilometervergoeding in.')
                    if rate < 0:
                        raise ValueError('Kilometervergoeding mag niet negatief zijn.')
                    value = format(rate.normalize(), 'f')
                if value or key in allow_empty:
                    con.execute('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))
        count = con.execute('SELECT COUNT(*) FROM events').fetchone()[0]
        if count == 0 and payload.get('initial_odometer') not in (None, ''):
            initial = to_float(payload.get('initial_odometer'))
            if initial is not None and initial >= 0:
                con.execute("INSERT INTO events(created_at,type,odometer,note) VALUES(?,?,?,?)", (iso_local(), 'odometer', initial, 'Begin-kilometerstand'))
        con.commit()
    publish_sensors_async()
    return get_settings()


def sanitize_prefix(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r'[^a-z0-9_]+', '_', value)
    value = re.sub(r'_+', '_', value).strip('_')
    return value or 'auto'


def to_float(v: Any) -> float | None:
    try:
        if v is None or v == '':
            return None
        return float(str(v).replace(',', '.'))
    except Exception:
        return None


def parse_dt(value: str | None) -> datetime:
    if not value:
        return now_local()
    s = value.strip()
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz())
        return dt.astimezone(tz())
    except Exception:
        return now_local()


def http_json(url: str, *, method: str = 'GET', payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: int = 10) -> dict[str, Any]:
    body = json.dumps(payload).encode('utf-8') if payload is not None else None
    req_headers = {'Accept': 'application/json'}
    if payload is not None:
        req_headers['Content-Type'] = 'application/json'
    req_headers.update(headers or {})
    req = urllib.request.Request(url, data=body, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw.decode('utf-8')) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            data = json.loads(exc.read().decode('utf-8'))
            detail = data.get('error', {}).get('message') or data.get('error') or ''
        except Exception:
            detail = ''
        raise ValueError(f'Externe dienst gaf fout {exc.code}' + (f': {detail}' if detail else '.'))
    except urllib.error.URLError as exc:
        raise ValueError(f'Externe dienst niet bereikbaar: {exc.reason}')




try:
    from . import google_places
except ImportError:
    import google_places

try:
    from . import routing
except ImportError:
    import routing

try:
    from . import home_assistant
except ImportError:
    import home_assistant

try:
    from . import trips
except ImportError:
    import trips

try:
    from . import assistant
except ImportError:
    import assistant

try:
    from . import odometer_control
except ImportError:
    import odometer_control


def distance_segment_snapshot(trip, end):
    return odometer_control.segment_snapshot(SimpleNamespace(**globals()), trip, end)


def physical_trip_submit(payload, kind, binding, arrival_id=None):
    return odometer_control.submit(SimpleNamespace(**globals()), payload, kind, binding, arrival_id)


def _places_dependencies() -> dict[str, Any]:
    return {
        'load_options': load_options,
        'http_json': http_json,
        'haversine_m': haversine_m,
        'to_float': to_float,
        'db': db,
        'DB_LOCK': DB_LOCK,
    }


def places_key() -> str:
    return google_places.places_key(dependencies=_places_dependencies())


def places_radius_m() -> int:
    return google_places.places_radius_m(dependencies=_places_dependencies())


def places_max_results() -> int:
    return google_places.places_max_results(dependencies=_places_dependencies())


def google_nearby(lat: float, lon: float) -> list[dict[str, Any]]:
    return google_places.google_nearby(lat, lon, dependencies=_places_dependencies())


def google_places_text_search(query: str, location: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return google_places.google_places_text_search(query, location=location, dependencies=_places_dependencies())


def google_place_details(place_id: str) -> dict[str, Any] | None:
    return google_places.google_place_details(place_id, dependencies=_places_dependencies())


def confirmed_correction_address(change: dict[str, Any]) -> dict[str, Any]:
    """Verify the user's chosen Places result, never geocode arbitrary typed text."""
    place_id = str(change.get('place_id') or '').strip()
    if not place_id:
        raise ValueError('Selecteer een volledig adres uit de Google-resultaten voordat je opslaat.')
    try:
        selected = google_place_details(place_id)
    except Exception:
        selected = None
    if not selected:
        raise ValueError('Google kon het gekozen adres niet bevestigen. De rit is niet gewijzigd. Probeer later opnieuw.')
    components = {kind for c in selected.get('address_components', [])
                  if c.get('longText') or c.get('shortText') for kind in c.get('types', [])}
    if not {'route', 'street_number', 'postal_code'} <= components or not components.intersection({'locality', 'postal_town'}):
        raise ValueError('Kies een volledig Google-adres met straat, huisnummer, postcode en plaats.')
    address = selected.get('address') or ''
    if selected.get('place_id') != place_id or not address or len(address) > 500 or address != change.get('address'):
        raise ValueError('Het adres komt niet overeen met het gekozen Google-resultaat. Zoek en selecteer het adres opnieuw.')
    return selected


def google_reverse_geocode(lat: float, lon: float) -> dict[str, Any]:
    return google_places.google_reverse_geocode(lat, lon, dependencies=_places_dependencies())


def nearby_house_numbers(lat: float, lon: float) -> dict[str, Any]:
    return google_places.nearby_house_numbers(lat, lon, dependencies=_places_dependencies())


def search_street_house_number(context: str, house_number: str) -> dict[str, Any]:
    return google_places.search_street_house_number(context, house_number, dependencies=_places_dependencies())


def cached_report_address(lat: float, lon: float) -> str:
    return google_places.cached_report_address(lat, lon, dependencies=_places_dependencies())


def refresh_report_addresses() -> None:
    return google_places.refresh_report_addresses(dependencies=_places_dependencies())


def _report_address_worker() -> None:
    return google_places._report_address_worker(dependencies=_places_dependencies())


def dutch_date(value: Any) -> str:
    dt = parse_dt(value) if not isinstance(value, datetime) else value.astimezone(tz())
    days = ('maandag', 'dinsdag', 'woensdag', 'donderdag', 'vrijdag', 'zaterdag', 'zondag')
    months = ('januari', 'februari', 'maart', 'april', 'mei', 'juni', 'juli', 'augustus', 'september', 'oktober', 'november', 'december')
    return f'{days[dt.weekday()]} {dt.day} {months[dt.month - 1]} {dt.year}'


def trip_location_details(stop: dict[str, Any], resolve: bool = True) -> dict[str, Any]:
    # A confirmed address must not be replaced by a nearby HA zone or geocoder.
    manual = str(stop.get('manual_label') or '').strip()
    if manual:
        return {'label': manual, 'address': manual, 'google_maps_uri': 'https://www.google.com/maps/search/?api=1&query=' + quote(manual)}
    kp = known_place_by_id(stop.get('known_place_id')) if stop.get('known_place_id') else None
    lat, lon = to_float(stop.get('latitude')), to_float(stop.get('longitude'))
    address = cached_report_address(lat, lon) if lat is not None and lon is not None else ''
    if address:
        name = str(kp.get('name') or '') if kp else ''
        label = (name + ' - ' if name else '') + address
        return {'label': label, 'address': address, 'google_maps_uri': f'https://www.google.com/maps/search/?api=1&query={lat},{lon}'}
    if kp:
        name = str(kp.get('name') or 'Bekende plek').strip()
        known_address = str(kp.get('address') or '').strip()
        label = f'{name} - {known_address}' if known_address else name
        if lat is not None and lon is not None:
            maps = f'https://www.google.com/maps/search/?api=1&query={lat},{lon}'
        elif known_address:
            maps = 'https://www.google.com/maps/search/?api=1&query=' + quote(known_address)
        else:
            maps = ''
        return {'label': label, 'address': known_address or name, 'google_maps_uri': maps}
    place_id = str(stop.get('place_id') or '').strip()
    if place_id and resolve:
        details = google_place_details(place_id)
        if details:
            label = details.get('address') or details.get('name') or 'Locatie'
            return {'label': label, 'address': details.get('address') or '', 'google_maps_uri': details.get('google_maps_uri') or ''}
    if lat is not None and lon is not None:
        details = google_reverse_geocode(lat, lon) if resolve else {}
        return {'label': details.get('address') or f'{lat:.5f}, {lon:.5f}', 'address': details.get('address') or '', 'google_maps_uri': details.get('google_maps_uri') or ''}
    return {'label': 'Locatie onbekend', 'address': '', 'google_maps_uri': ''}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return routing.haversine_m(lat1, lon1, lat2, lon2)


def get_route_distance(origin_lat: float, origin_lon: float, dest_lat: float, dest_lon: float) -> dict[str, Any]:
    return routing.get_route_distance(
        origin_lat,
        origin_lon,
        dest_lat,
        dest_lon,
        dependencies={'api_key': places_key, 'http_json': http_json},
    )


def _valid_coordinates(latitude: Any, longitude: Any) -> tuple[float, float] | None:
    lat, lon = to_float(latitude), to_float(longitude)
    if lat is None or lon is None or not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _fixed_destination(category: str, label: str) -> dict[str, Any]:
    option = f'{category}_shortcut_address'
    address = str(load_options().get(option) or '').strip()
    target = ' '.join(address.split()).casefold()
    matches = []
    for place in known_places_all():
        name = str(place.get('name') or '').strip().casefold()
        stored = str(place.get('address') or '').strip()
        if not stored or not _valid_coordinates(place.get('latitude'), place.get('longitude')):
            continue
        if target:
            if ' '.join(stored.split()).casefold() != target:
                continue
        elif place.get('category') != category and name != label.casefold():
            continue
        matches.append(place)

    if len(matches) == 1:
        place = matches[0]
        return {
            'address': place['address'], 'latitude': float(place['latitude']),
            'longitude': float(place['longitude']), 'place_id': place.get('place_id') or '',
            'known_place_id': place['id'], 'source': 'known_place',
        }
    if not address:
        raise ValueError(f'Stel voor {label} een bekende plek met die categorie in, '
                         f'of vul {option} in bij de appconfiguratie in Home Assistant.')

    places = google_places_text_search(address)
    for place in places:
        found_address = ' '.join(str(place.get('address') or '').split()).casefold().rstrip(' ,.')
        if found_address != target and not found_address.startswith(target + ','):
            continue
        coords = _valid_coordinates(place.get('latitude'), place.get('longitude'))
        if not coords:
            continue
        return {
            'address': address,
            'latitude': coords[0],
            'longitude': coords[1],
            'place_id': str(place.get('place_id') or ''),
            'known_place_id': None,
            'source': 'google_places',
        }
    raise ValueError(f'Google Places kon {address} niet met geldige coördinaten vinden.')


def home_destination() -> dict[str, Any]:
    return _fixed_destination('home', 'Thuis')


def school_destination() -> dict[str, Any]:
    return _fixed_destination('school', 'School')


def preview_business_destination(payload: dict[str, Any]) -> dict[str, Any]:
    """Preview the selected active-trip destination using the existing route helper."""
    trip = active_business_trip()
    if not trip or not trip.get('stops'):
        raise ValueError('Er is geen actieve ritregistratie.')
    destination = _valid_coordinates(payload.get('latitude'), payload.get('longitude'))
    if not destination:
        raise ValueError('Geen geldige bestemmingscoördinaten ontvangen.')
    last = trip['stops'][-1]
    origin = _valid_coordinates(last.get('latitude'), last.get('longitude'))
    if not origin:
        raise ValueError('Het vorige adres heeft geen geldige coördinaten.')
    route = get_route_distance(origin[0], origin[1], destination[0], destination[1])
    distance_m = to_float(route.get('distance_m'))
    source = route.get('type') if route.get('type') in {'route', 'gps'} else 'gps'
    base = to_float(last.get('odometer'))
    calibration = distance_calibration()
    suggested = None
    if base is not None and distance_m is not None and distance_m > 0:
        factor = 1.0 if source == 'route' else float(calibration.get('factor') or 1.0)
        suggested = round(base + distance_m / 1000.0 * factor)
    return {
        'distance_m': round(distance_m) if distance_m is not None else None,
        'distance_source': source,
        'base_odometer': base,
        'suggested_odometer': suggested,
        'calibration': calibration,
    }


def ha_request(method: str, path: str, payload: dict[str, Any] | None = None, timeout: int = 8) -> Any:
    return home_assistant.ha_request(method, path, payload, timeout)


def ha_get(path: str) -> Any:
    return home_assistant.ha_get(path, dependencies={'ha_request': ha_request})


def ha_post(path: str, payload: dict[str, Any]) -> Any:
    return home_assistant.ha_post(path, payload, dependencies={'ha_request': ha_request})


def ha_notify_services() -> list[dict[str, str]]:
    return home_assistant.ha_notify_services(dependencies={'ha_get': ha_get})


def _ha_ws_open(timeout: int = 10):
    return home_assistant._ha_ws_open(timeout)


def ha_ws_command(command: dict[str, Any], timeout: int = 10) -> Any:
    return home_assistant.ha_ws_command(
        command,
        timeout,
        dependencies={'ha_ws_open': _ha_ws_open},
    )


def location_entities() -> list[dict[str, Any]]:
    return home_assistant.location_entities(dependencies={'ha_get': ha_get, 'to_float': to_float})


def location_from_entity(entity_id: str) -> dict[str, Any]:
    return home_assistant.location_from_entity(
        entity_id,
        dependencies={'ha_get': ha_get, 'to_float': to_float},
    )

def rows_events() -> list[dict[str, Any]]:
    with DB_LOCK, db() as con:
        rows = [dict(r) for r in con.execute('SELECT * FROM events ORDER BY created_at ASC, odometer ASC, id ASC')]
    prev = None
    for row in rows:
        odo = float(row['odometer'])
        unreliable = bool(row.get('kilometer_conflict')) or (
            prev is not None and (
                bool(prev.get('kilometer_conflict')) or odo < float(prev['odometer'])
            )
        )
        row.pop('fuel_submission', None)
        row['distance_unreliable'] = unreliable
        row['delta_km'] = (odo - float(prev['odometer'])) if prev is not None and not unreliable else 0.0
        row['cost'] = (float(row['liters'] or 0) * float(row['price_per_liter'] or 0)) if row['type'] == 'fuel' else 0.0
        prev = row
    return rows


def validate_odometer(created_at: str, odometer: float, ignore_id: int | None = None) -> tuple[bool, str]:
    if not math.isfinite(odometer) or odometer < 0:
        return False, 'Vul een geldige kilometerstand in.'
    settings = get_settings()
    started = settings.get('administration_started_at')
    if started and (parse_dt(created_at) < parse_dt(started) or
                    odometer < float(settings['administration_baseline'])):
        return False, 'Deze registratie ligt vóór het startpunt van de nieuwe administratie.'
    params_prev: list[Any] = [created_at]
    params_next: list[Any] = [created_at]
    extra = ''
    if ignore_id is not None:
        extra = ' AND id != ?'
        params_prev.append(ignore_id)
        params_next.append(ignore_id)
    with DB_LOCK, db() as con:
        prev = con.execute(f'SELECT odometer FROM events WHERE created_at <= ?{extra} ORDER BY created_at DESC, id DESC LIMIT 1', params_prev).fetchone()
        nxt = con.execute(f'SELECT odometer FROM events WHERE created_at > ?{extra} ORDER BY created_at ASC, id ASC LIMIT 1', params_next).fetchone()
    if prev and odometer < float(prev['odometer']):
        return False, f'Kilometerstand is lager dan de vorige registratie ({float(prev["odometer"]):.0f} km).'
    if nxt and odometer > float(nxt['odometer']):
        return False, f'Kilometerstand is hoger dan een latere registratie ({float(nxt["odometer"]):.0f} km).'
    return True, ''


class FuelKilometerConflict(ValueError):
    """A historical receipt needs a conscious, snapshot-bound override."""

    def __init__(self, conflicts: list[dict[str, Any]], confirmation_key: str):
        self.conflicts = conflicts
        self.confirmation_key = confirmation_key
        explanation = ' '.join(item['message'] for item in conflicts)
        super().__init__(explanation + ' Bevestig het kilometerconflict om deze historische tankbon op te slaan.')


def _fuel_odometer_hard_error(created_at: str, odometer: float) -> str:
    if not math.isfinite(odometer) or odometer < 0:
        return 'Vul een geldige kilometerstand in.'
    settings = get_settings()
    started = settings.get('administration_started_at')
    if started and (parse_dt(created_at) < parse_dt(started) or
                    odometer < float(settings['administration_baseline'])):
        return 'Deze registratie ligt vóór het startpunt van de nieuwe administratie.'
    return ''


def _fuel_kilometer_conflicts(con: sqlite3.Connection, created_at: str, odometer: float) -> list[dict[str, Any]]:
    """Compare only reliable immediate chronological neighbors, including same-minute entries."""
    prev = con.execute(
        """SELECT id,created_at,type,odometer FROM events
           WHERE COALESCE(kilometer_conflict,0)=0
           AND (created_at < ? OR (created_at = ? AND odometer <= ?))
           ORDER BY created_at DESC, odometer DESC, id DESC LIMIT 1""",
        (created_at, created_at, odometer),
    ).fetchone()
    nxt = con.execute(
        """SELECT id,created_at,type,odometer FROM events
           WHERE COALESCE(kilometer_conflict,0)=0
           AND (created_at > ? OR (created_at = ? AND odometer >= ?))
           ORDER BY created_at ASC, odometer ASC, id ASC LIMIT 1""",
        (created_at, created_at, odometer),
    ).fetchone()
    conflicts: list[dict[str, Any]] = []
    for direction, row, invalid in (
        ('eerdere', prev, prev is not None and odometer < float(prev['odometer'])),
        ('latere', nxt, nxt is not None and odometer > float(nxt['odometer'])),
    ):
        if not invalid:
            continue
        km = float(row['odometer'])
        message = (f'Kilometerstand is lager dan de vorige registratie ({km:.0f} km).'
                   if direction == 'eerdere'
                   else f'Kilometerstand is hoger dan een latere registratie ({km:.0f} km).')
        conflicts.append({
            'direction': direction, 'id': int(row['id']), 'type': row['type'],
            'created_at': row['created_at'], 'odometer': km, 'message': message,
        })
    return conflicts


def validate_fuel_odometer(created_at: str, odometer: float) -> tuple[bool, str]:
    """Keep normal validation strict; only add_fuel can accept confirmed historical conflicts."""
    hard_error = _fuel_odometer_hard_error(created_at, odometer)
    if hard_error:
        return False, hard_error
    with DB_LOCK, db() as con:
        conflicts = _fuel_kilometer_conflicts(con, created_at, odometer)
    return (False, conflicts[0]['message']) if conflicts else (True, '')


def add_odometer(payload: dict[str, Any]) -> dict[str, Any]:
    odo = to_float(payload.get('odometer'))
    if odo is None or odo < 0:
        raise ValueError('Vul een geldige kilometerstand in.')
    dt = parse_dt(payload.get('created_at'))
    created = iso_local(dt)
    ok, msg = validate_odometer(created, odo)
    if not ok:
        raise ValueError(msg)
    note = str(payload.get('note') or '').strip()[:200]
    with DB_LOCK, db() as con:
        cur = con.execute('INSERT INTO events(created_at,type,odometer,note) VALUES(?,?,?,?)', (created, 'odometer', odo, note))
        rid = int(cur.lastrowid)
        audit('create', 'odometer', rid, {'odometer': odo, 'note': note}, con=con)
        con.commit()
    publish_sensors_async()
    return {'ok': True, 'id': rid}


def add_fuel(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get('receipt_data_url'):
        raise ValueError('Scan eerst de tankbon. Zonder bon kun je niet opslaan.')
    odo = to_float(payload.get('odometer'))
    liters = to_float(payload.get('liters'))
    price = to_float(payload.get('price_per_liter'))
    if odo is None or not math.isfinite(odo) or odo < 0:
        raise ValueError('Vul een geldige kilometerstand in.')
    if liters is None or not math.isfinite(liters) or liters <= 0 or liters > 250:
        raise ValueError('Vul een geldig aantal liters in.')
    if price is None or not math.isfinite(price) or price <= 0 or price > 10:
        raise ValueError('Vul een geldige prijs per liter in.')
    created = iso_local(parse_dt(payload.get('created_at')))
    station = str(payload.get('station') or '').strip()[:100]
    place_id = str(payload.get('place_id') or '').strip()[:255]
    lat = to_float(payload.get('latitude'))
    lon = to_float(payload.get('longitude'))
    accuracy = to_float(payload.get('location_accuracy'))
    location_source = str(payload.get('location_source') or '').strip()[:40]
    if lat is not None and not (-90 <= lat <= 90):
        lat = None
    if lon is not None and not (-180 <= lon <= 180):
        lon = None
    note = str(payload.get('note') or '').strip()[:200]
    full_tank = 1 if bool(payload.get('full_tank', True)) else 0
    # Preserve the user's address exactly; unknown details remain unknown.
    # Missing address must not block a normal fuel registration.
    fuel_address = ' '.join(str(payload.get('fuel_address') or '').split())[:220]

    with DB_LOCK, db() as con:
        submission = payload.get('submission')
        if submission:
            if not isinstance(submission, str) or not re.fullmatch('[a-f0-9]{32}', submission):
                raise ValueError('Ongeldige formuliercode.')
            signature = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            existing = con.execute(
                'SELECT * FROM events WHERE fuel_submission LIKE ?', (submission + ':%',)
            ).fetchone()
            if existing:
                if existing['fuel_submission'] != submission + ':' + signature:
                    raise ValueError('Al opgeslagen. Sluit het formulier en controleer de tankbeurt.')
                return dict(ok=True, id=existing['id'], cost=round(liters * price, 2),
                            receipt=bool(existing['receipt_path']),
                            kilometer_conflict=bool(existing['kilometer_conflict']))
        hard_error = _fuel_odometer_hard_error(created, odo)
        if hard_error:
            raise ValueError(hard_error)
        duplicate = con.execute(
            """SELECT id FROM events
               WHERE type='fuel' AND created_at=? AND odometer=? AND liters=? AND price_per_liter=?
               LIMIT 1""",
            (created, odo, liters, price),
        ).fetchone()
        if duplicate:
            raise ValueError('Deze tankbeurt bestaat al.')

        conflicts = _fuel_kilometer_conflicts(con, created, odo)
        latest = con.execute('SELECT created_at FROM events ORDER BY created_at DESC LIMIT 1').fetchone()
        historical = bool(latest and created < str(latest['created_at']))
        if conflicts:
            if not historical:
                raise ValueError(conflicts[0]['message'])
            snapshot = json.dumps([created, odo, conflicts], ensure_ascii=False, sort_keys=True)
            key = hashlib.sha256(snapshot.encode('utf-8')).hexdigest()
            confirmed = payload.get('confirm_kilometer_conflict') is True
            supplied_key = str(payload.get('conflict_confirmation_key') or '')
            if not confirmed or not hmac.compare_digest(supplied_key, key):
                raise FuelKilometerConflict(conflicts, key)

        cur = con.execute("""
            INSERT INTO events(
                created_at,type,odometer,liters,price_per_liter,station,full_tank,note,
                place_id,latitude,longitude,location_accuracy,location_source,kilometer_conflict,fuel_address
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (created, 'fuel', odo, liters, price, station, full_tank, note,
              place_id or None, lat, lon, accuracy, location_source or None, int(bool(conflicts)), fuel_address))
        rid = int(cur.lastrowid)
        # Reuse the fuel event as the odometer event for this stop.
        active = con.execute(
            "SELECT id,trip_type FROM business_trips WHERE status='active' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if active and not conflicts:
            previous = con.execute(
                'SELECT * FROM trip_stops WHERE trip_id=? ORDER BY sequence_no DESC LIMIT 1',
                (active['id'],),
            ).fetchone()
            if previous and parse_dt(created) >= parse_dt(str(previous['created_at'])):
                if odo < float(previous['odometer']):
                    raise ValueError('Tankkilometerstand ligt vóór de laatste ritstop.')
                segment = str(previous['segment_trip_type'] or active['trip_type'] or '')
                if segment not in ('business', 'private'):
                    segment = None
                con.execute(
                    """INSERT INTO trip_stops(
                        trip_id,sequence_no,created_at,odometer,latitude,longitude,
                        location_accuracy,location_source,place_id,manual_label,note,
                        event_id,fuel_event_id,segment_trip_type,segment_classification_source
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (active['id'], int(previous['sequence_no']) + 1, created, odo,
                     lat, lon, accuracy, location_source or None, place_id or None,
                     fuel_address or 'Adres tankstop nog niet bevestigd',
                     ('Tankbeurt bij ' + (station or 'onbekend tankstation'))[:200],
                     rid, rid, segment, 'fuel-stop'),
                )
        if submission:
            con.execute('UPDATE events SET fuel_submission=? WHERE id=?',
                        (submission + ':' + signature, rid))
        audit('create', 'fuel', rid, {
            'odometer': odo, 'liters': liters, 'price_per_liter': price,
            'station': station or place_id, 'fuel_address': fuel_address,
            'kilometer_conflict': bool(conflicts),
            'conflicts': conflicts,
        }, con=con)
        receipt_name = save_receipt_data(str(payload.get('receipt_data_url') or ''), rid)
        try:
            if receipt_name:
                con.execute('UPDATE events SET receipt_path=? WHERE id=?', (receipt_name, rid))
                audit('receipt', 'fuel', rid, {'file': receipt_name}, con=con)
            con.commit()
        except Exception:
            if receipt_name:
                (RECEIPT_DIR / receipt_name).unlink(missing_ok=True)
            raise
    publish_sensors_async()
    return {'ok': True, 'id': rid, 'cost': round(liters * price, 2),
            'receipt': bool(receipt_name), 'kilometer_conflict': bool(conflicts)}



class FuelReceiptLinkConflict(ValueError):
    def __init__(self, message: str, code: str):
        self.code = code
        super().__init__(message)


def link_existing_fuel_receipt(event_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Link an existing or new archive PDF; never modify fuel facts or prior files."""
    with DB_LOCK, db() as con:
        row = con.execute(
            "SELECT id, receipt_path, receipt_archive_id FROM events WHERE id=? AND type='fuel'",
            (event_id,)).fetchone()
        if not row:
            raise ValueError('Deze tankregistratie bestaat niet.')
        if (row['receipt_path'] or row['receipt_archive_id']) and payload.get('confirm_replace') is not True:
            raise FuelReceiptLinkConflict(
                'Er is al een bon gekoppeld. Bevestig expliciet dat je de koppeling wilt vervangen.',
                'FUEL_RECEIPT_EXISTS')
        archive_id = payload.get('archive_id')
        pdf_data = payload.get('pdf_data_url')
        if (archive_id is None) == (pdf_data is None):
            raise ValueError('Kies één PDF uit het archief of upload een bon.')
        if archive_id is not None:
            if type(archive_id) is not int or archive_id <= 0:
                raise ValueError('Kies een geldige PDF uit het archief.')
            if archive_id == row['receipt_archive_id']:
                raise ValueError('Deze bon is al gekoppeld.')
            try:
                path, filename = receipt_archive.entry(
                    con, DATA_DIR / 'receipt_archive', RECEIPT_DIR, str(archive_id))
            except FileNotFoundError:
                raise ValueError('De gekozen archiefbon bestaat niet meer.') from None
            if path.suffix.lower() != '.pdf':
                raise ValueError('Alleen PDF-bonnen kunnen gekoppeld worden.')
        else:
            result = receipt_archive.save(
                con, DATA_DIR / 'receipt_archive', str(pdf_data or ''),
                str(payload.get('filename') or ''),
                payload.get('confirm_duplicate') is True)
            if result.get('confirmation_required'):
                raise FuelReceiptLinkConflict(
                    'Mogelijk dubbele PDF. Controleer de bon en bevestig expliciet.',
                    'RECEIPT_DUPLICATE')
            archive_id = int(result['id'])
            filename = result['filename']
        con.execute('UPDATE events SET receipt_archive_id=? WHERE id=?', (archive_id, event_id))
        audit('receipt_link', 'fuel', event_id,
              {'archive_id': archive_id, 'replaced': bool(row['receipt_path'] or row['receipt_archive_id'])},
              con=con)
        con.commit()
        return {'ok': True, 'event_id': event_id, 'archive_id': archive_id, 'filename': filename}


RECEIPT_DIR = DATA_DIR / 'receipts'


def backup_config() -> dict[str, Any]:
    opts = load_options()
    return {
        'daily': option_bool(opts.get('daily_reports_enabled',True)),
        'daily_folder': str(opts.get('daily_reports_folder') or '').strip().split('?')[0].rstrip('/').split('/')[-1],
        'enabled': option_bool(opts.get('google_drive_enabled')),
        'folder_id': str(opts.get('google_drive_folder_id') or '').strip(),
        'credentials': str(opts.get('google_drive_service_account_json') or '').strip(),
        'oauth': str(opts.get('google_drive_oauth_json') or '').strip(),
        'password': str(opts.get('backup_encryption_password') or ''),
        'hour': max(0, min(23, int(opts.get('backup_hour') or 3))),
        'retention_days': max(0, min(365, int(opts.get('backup_retention_days', 30)))),
    }


DAILY_JOB = {'busy':False, 'message':''}


def start_daily(mode):
    global DAILY_JOB
    if mode not in ('today','missing'):
        raise ValueError('Kies een geldige rapportactie.')
    if not backup_status()['daily_ready']:
        raise ValueError('Controleer de instellingen van het dagarchief.')
    if not BACKUP_LOCK.acquire(blocking=False):
        raise ValueError('Er loopt al een back-up. Probeer het straks opnieuw.')
    DAILY_JOB = {'busy':True,'message':'Drive controleren en dagrapporten opslaan…'}

    def worker():
        global DAILY_JOB
        message = 'Opslaan mislukt. Probeer opnieuw.'
        try:
            message = daily.run(sys.modules[__name__],now_local(),mode)
        except Exception:
            print('Handmatige rapportactie mislukt.',flush=True)
        finally:
            DAILY_JOB = {'busy':False,'message':message}
            BACKUP_LOCK.release()
    try:
        threading.Thread(target=worker,daemon=True).start()
    except Exception:
        DAILY_JOB = {'busy':False,'message':'Starten mislukt.'}
        BACKUP_LOCK.release()
        raise
    return backup_status()


def backup_status() -> dict[str, Any]:
    cfg = backup_config()
    state = assistant_state_get('backup_status', {}) or {}
    archive = assistant_state_get('daily_archive',{}) or {}
    if archive.get('folder')!=cfg['daily_folder']:
        archive={}
    folder = cfg['daily_folder']
    valid = bool(re.fullmatch('[a-zA-Z0-9_-]+',folder))
    ready = bool(cfg['daily'] and cfg['oauth'] and valid)
    now = now_local()
    next_day = now.date()+timedelta(days=int((now.hour,now.minute)>=(23,59)))
    last = 'Nog geen dagrapport opgeslagen'
    if archive.get('last_ok_at'):
        last = datetime.fromisoformat(archive['last_ok_at']).strftime('%d-%m-%Y om %H:%M')
    elif archive.get('last'):
        last = 'Rapport van '+archive['last']+' (tijd onbekend)'
    return {
        'daily_ready':ready,
        'daily_url':'https://drive.google.com/drive/folders/'+folder if valid else '',
        'daily_last':last,
        'daily_next':next_day.strftime('%d-%m-%Y om 23.59 uur') if ready else 'Niet gepland',
        'daily_job':DAILY_JOB,
        'daily_error':bool(archive.get('error')),
        'daily_status': ('Automatisch opslaan uit' if not cfg['daily'] else
                         'Vul de rapportmap en Google OAuth in bij de app-configuratie.' if not ready else
                         'Automatisch opslaan aan'),
        'enabled': cfg['enabled'],
        'configured': bool(cfg['enabled'] and cfg['folder_id'] and (cfg['credentials'] or cfg['oauth']) and len(cfg['password']) >= 12),
        'hour': cfg['hour'],
        'retention_days': cfg['retention_days'],
        'last_ok_at': state.get('last_ok_at') or '',
        'last_file': state.get('last_file') or '',
        'last_error': state.get('last_error') or '',
    }


def _encrypted_backup_file(password: str) -> Path:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    backup_dir = DATA_DIR / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_local().strftime('%Y%m%d_%H%M%S')
    db_copy = backup_dir / f'.rit_tank_{stamp}.db'
    zip_path = backup_dir / f'.rit_tank_{stamp}.zip'
    out_path = backup_dir / f'RitTank_{stamp}.rtbackup'
    try:
        with DB_LOCK, db() as source, sqlite3.connect(db_copy) as target:
            source.backup(target)
        with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(db_copy, 'rit_tank.db')
            if RECEIPT_DIR.exists():
                for receipt in RECEIPT_DIR.iterdir():
                    if receipt.is_file():
                        archive.write(receipt, f'receipts/{receipt.name}')
            persistent_archive = DATA_DIR / 'receipt_archive'
            if persistent_archive.exists():
                for receipt_pdf in persistent_archive.glob('*.pdf'):
                    if receipt_pdf.is_file():
                        archive.write(receipt_pdf, f'receipt_archive/{receipt_pdf.name}')
            archive.writestr('backup.json', json.dumps({
                'app': 'Rit & Tank', 'version': APP_VERSION, 'created_at': iso_local(), 'format': 1,
            }, ensure_ascii=False, indent=2))
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=310000).derive(password.encode('utf-8'))
        encrypted = AESGCM(key).encrypt(nonce, zip_path.read_bytes(), b'RIT_TANK_BACKUP_V1')
        out_path.write_bytes(b'RITTANK1' + salt + nonce + encrypted)
        os.chmod(out_path, 0o600)
        return out_path
    finally:
        db_copy.unlink(missing_ok=True)
        zip_path.unlink(missing_ok=True)


def drive_service(cfg: dict[str, Any]):
    from googleapiclient.discovery import build
    if not cfg['enabled'] or not cfg['folder_id']:
        raise ValueError('Schakel Google Drive in en vul de doelmap in de add-onconfiguratie in.')
    try:
        if cfg['oauth']:
            from google.oauth2.credentials import Credentials
            credentials = Credentials.from_authorized_user_info(json.loads(cfg['oauth']))
        else:
            from google.oauth2.service_account import Credentials
            credentials = Credentials.from_service_account_info(json.loads(cfg['credentials']), scopes=['https://www.googleapis.com/auth/drive'])
    except Exception:
        raise ValueError('Google-inloggegevens ontbreken of zijn ongeldig. Controleer de add-onconfiguratie.') from None
    service = build('drive', 'v3', credentials=credentials, cache_discovery=False)
    # Service accounts cannot own files in a personal My Drive.
    folder = service.files().get(fileId=cfg['folder_id'], fields='id,mimeType,driveId,trashed', supportsAllDrives=True).execute()
    if folder.get('trashed') or folder.get('mimeType') != 'application/vnd.google-apps.folder':
        raise ValueError('De gekozen Drive-map bestaat niet of is verwijderd.')
    if not cfg['oauth'] and not folder.get('driveId'):
        raise ValueError('Een service-account vereist een Gedeelde Drive. Gebruik OAuth voor een gewone Google Drive.')
    return service


def archive_pdf(payload: dict[str, Any]) -> dict[str, Any]:
    """Upload the exact PDF the user previewed; archives never enter backup cleanup."""
    try:
        raw = base64.b64decode(str(payload.get('pdf_base64') or ''), validate=True)
    except Exception:
        raise ValueError('Ongeldig PDF-bestand.') from None
    if not raw.startswith(b'%PDF-') or len(raw) > 8 * 1024 * 1024:
        raise ValueError('PDF ontbreekt of is groter dan 8 MB.')
    name = re.sub(r'[^A-Za-z0-9_.-]', '_', str(payload.get('filename') or 'rittenregistratie.pdf'))[:160]
    if not name.lower().endswith('.pdf'):
        name += '.pdf'
    cfg = backup_config()
    try:
        service = drive_service(cfg)
        from googleapiclient.http import MediaIoBaseUpload
        uploaded = service.files().create(
            body={'name': name, 'parents': [cfg['folder_id']],
                  'appProperties': {'rit_tank_kind': 'pdf_archive'},
                  'description': 'Permanent PDF-archief Rit & Tank'},
            media_body=MediaIoBaseUpload(io.BytesIO(raw), mimetype='application/pdf', resumable=True),
            fields='id,name', supportsAllDrives=True,
        ).execute()
        return {'ok': True, 'name': uploaded['name']}
    except ValueError:
        raise
    except Exception:
        raise ValueError('Opslaan in Google Drive mislukt. Controleer de verbinding, toegang en beschikbare ruimte.') from None


def prune_drive_backups(service, cfg: dict[str, Any]) -> None:
    if cfg['retention_days'] == 0:
        return
    cutoff = (datetime.utcnow() - timedelta(days=cfg['retention_days'])).isoformat(timespec='seconds') + 'Z'
    folder = cfg['folder_id'].replace('\\', '\\\\').replace("'", "\\'")
    query = f"'{folder}' in parents and appProperties has {{ key='rit_tank_kind' and value='backup' }} and createdTime < '{cutoff}' and trashed = false"
    token = None
    while True:
        response = service.files().list(q=query, fields='nextPageToken,files(id,name)', pageToken=token,
                                        supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        for item in response.get('files', []):
            if re.fullmatch(r'RitTank_\d{8}_\d{6}\.rtbackup', item.get('name', '')):
                service.files().delete(fileId=item['id'], supportsAllDrives=True).execute()
        token = response.get('nextPageToken')
        if not token:
            break


def run_drive_backup() -> dict[str, Any]:
    if not BACKUP_LOCK.acquire(blocking=False):
        raise ValueError('Er loopt al een back-up.')
    path = None
    try:
        cfg = backup_config()
        if not cfg['enabled']:
            raise ValueError('Google Drive-back-up staat niet aan.')
        if not cfg['folder_id'] or not (cfg['credentials'] or cfg['oauth']):
            raise ValueError('Google Drive-map of inloggegevens ontbreken.')
        if len(cfg['password']) < 12:
            raise ValueError('Kies een back-upwachtwoord van minimaal 12 tekens.')
        from googleapiclient.http import MediaFileUpload
        service = drive_service(cfg)
        path = _encrypted_backup_file(cfg['password'])
        uploaded = service.files().create(
            body={'name': path.name, 'parents': [cfg['folder_id']], 'description': 'Versleutelde Rit & Tank-back-up', 'appProperties': {'rit_tank_kind': 'backup'}},
            media_body=MediaFileUpload(str(path), mimetype='application/octet-stream', resumable=True),
            fields='id,name,createdTime', supportsAllDrives=True,
        ).execute()
        prune_drive_backups(service, cfg)
        state = {'last_ok_at': iso_local(), 'last_file': uploaded.get('name') or path.name, 'last_error': ''}
        assistant_state_set('backup_status', state)
        return {'ok': True, **state}
    except ValueError:
        raise
    except Exception as exc:
        state = assistant_state_get('backup_status', {}) or {}
        state['last_error'] = 'Google Drive-back-up mislukt. Controleer toegang, verbinding en opslagruimte.'
        assistant_state_set('backup_status', state)
        raise ValueError(state['last_error']) from None
    finally:
        if path:
            path.unlink(missing_ok=True)
        BACKUP_LOCK.release()


def _daily_reports_worker() -> None:
    while True:
        try:
            now = now_local()
            with BACKUP_LOCK:
                daily.run(sys.modules[__name__],now)
        except Exception:
            print('Dagarchief kon niet worden bijgewerkt.',flush=True)
        now=now_local()
        until_archive = (23-now.hour)*3600+(59-now.minute)*60-now.second
        time.sleep(min(900,until_archive) if until_archive>0 else 65)


def _backup_worker() -> None:
    while True:
        try:
            cfg = backup_config()
            status = backup_status()
            today = now_local().date().isoformat()
            last_day = str(status.get('last_ok_at') or '')[:10]
            if cfg['enabled'] and status['configured'] and now_local().hour >= cfg['hour'] and last_day != today:
                run_drive_backup()
        except Exception as exc:
            current = assistant_state_get('backup_status', {}) or {}
            current['last_error'] = str(exc)[:500]
            assistant_state_set('backup_status', current)
        time.sleep(900)


def audit(action: str, entity_type: str, entity_id: int | None, details: Any = None, *, con: sqlite3.Connection | None = None) -> None:
    payload = json.dumps(details if details is not None else {}, ensure_ascii=False, default=str)
    owned = con is None
    c = con or db()
    try:
        c.execute('INSERT INTO audit_log(created_at,action,entity_type,entity_id,details) VALUES(?,?,?,?,?)',
                  (iso_local(), action[:40], entity_type[:40], entity_id, payload[:12000]))
        if owned:
            c.commit()
    finally:
        if owned:
            c.close()


def recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    with DB_LOCK, db() as con:
        rows = [dict(r) for r in con.execute('SELECT * FROM audit_log ORDER BY id DESC LIMIT ?', (max(1, min(limit, 100)),))]
    labels = {'administration_reset':'Nieuwe administratie gestart','create':'Aangemaakt','update':'Gewijzigd','delete':'Verwijderd','stop':'Stop toegevoegd','finish':'Rit afgesloten','receipt':'Tankbon toegevoegd'}
    out=[]
    for r in rows:
        try: details=json.loads(r.get('details') or '{}')
        except Exception: details={}
        dt=parse_dt(r['created_at'])
        r['label']=labels.get(r['action'],r['action'])
        r['date_label']=dt.strftime('%d-%m-%Y %H:%M')
        r['details_obj']=details
        out.append(r)
    return out


def _snapshot_trip(con: sqlite3.Connection, trip_id: int) -> dict[str, Any]:
    return trips.snapshot_trip(con, trip_id)

def save_receipt_data(data_url: str, event_id: int) -> str | None:
    if not data_url:
        return None
    m=re.match(r'^data:(image/(?:jpeg|png|webp|heic|heif));base64,(.+)$',data_url,re.S|re.I)
    if not m:
        raise ValueError('Tankbon is geen ondersteunde afbeelding.')
    mime=m.group(1).lower()
    try:
        raw=base64.b64decode(m.group(2),validate=True)
    except Exception:
        raise ValueError('Tankbon kon niet worden gelezen.')
    if len(raw)>7*1024*1024:
        raise ValueError('Tankbon is te groot (maximaal 7 MB).')
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 26000000 or Image.MIME.get(image.format)!=mime:
                raise ValueError()
            image.load()
    except Exception:
        raise ValueError('De foto is niet leesbaar. Scan de tankbon opnieuw.') from None
    ext={'image/jpeg':'.jpg','image/png':'.png','image/webp':'.webp','image/heic':'.heic','image/heif':'.heif'}[mime]
    RECEIPT_DIR.mkdir(parents=True,exist_ok=True)
    path=RECEIPT_DIR/f'fuel_{event_id}{ext}'
    with tempfile.NamedTemporaryFile(dir=RECEIPT_DIR, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(raw)
            handle.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return path.name


def _image_data_url(data_url: str, max_bytes: int = 7 * 1024 * 1024) -> tuple[bytes, str]:
    m = re.match(r'^data:(image/(?:jpeg|png|webp));base64,(.+)$', str(data_url or ''), re.S | re.I)
    if not m:
        raise ValueError('Gebruik een JPG-, PNG- of WebP-afbeelding van de tankbon.')
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except Exception:
        raise ValueError('Tankbon kon niet worden gelezen.')
    if not raw or len(raw) > max_bytes:
        raise ValueError('Tankbon is leeg of groter dan 7 MB.')
    return raw, m.group(1).lower()


def parse_receipt_text(text: str) -> dict[str, Any]:
    lines = [re.sub(r'\s+', ' ', x).strip() for x in str(text or '').splitlines() if x.strip()]
    decimal = re.compile(r'(?<!\d)(\d{1,3}(?:[.,]\d{1,3}))(?!\d)')

    def numbers(line: str) -> list[float]:
        out = []
        for value in decimal.findall(line):
            try:
                out.append(float(value.replace(',', '.')))
            except Exception:
                pass
        return out

    liters = price = total = None
    for line in lines:
        low = line.casefold()
        vals = numbers(line)
        price_label = bool(re.search(r'/\s*l|per\s+liter|literprijs|eenheidsprijs|prijs\s*/', low))
        if liters is None and not price_label and vals and (re.search(r'\b(liter|liters|litres|ltr|volume|hoeveelheid)\b', low) or re.search(r'\d\s*l\b', low)):
            liters = next((v for v in vals if 1 <= v <= 250), None)
        if price is None and vals and price_label:
            price = next((v for v in vals if .5 <= v <= 5), None)
        if vals and any(word in low for word in ('totaal', 'total', 'te betalen', 'bedrag', 'amount')):
            plausible = [v for v in vals if 1 <= v <= 1000]
            if plausible:
                total = plausible[-1]
    # Common pump receipts: "32,45 L x 1,899" or a numeric row below headings.
    for index, line in enumerate(lines):
        row_values = numbers(line)
        # Numeric fuel table row: quantity, unit price, amount (labels may be above).
        if len(row_values) == 3:
            amount, unit_price, row_total = row_values
            if 1 <= amount <= 250 and .5 <= unit_price <= 5 and abs(amount * unit_price - row_total) <= .06:
                liters, price, total = liters or amount, price or unit_price, total or row_total
        match = re.search(r'(\d{1,3}[.,]\d{1,3})\s*(?:l(?:tr|iter)?\.?\s*)?[x×@]\s*(?:€\s*)?(\d[.,]\d{2,3})', line, re.I)
        if match:
            amount, unit_price = [float(v.replace(',', '.')) for v in match.groups()]
            if 1 <= amount <= 250 and .5 <= unit_price <= 5:
                liters = liters or amount
                price = price or unit_price
        if index + 1 < len(lines):
            low, following = line.casefold(), numbers(lines[index + 1])
            if not numbers(line) and following:
                if re.search(r'\b(liters?|ltr|volume|hoeveelheid)\b', low) and not re.search(r'per liter|literprijs|/\s*l', low):
                    liters = liters or next((v for v in following if 1 <= v <= 250), None)
                if re.search(r'literprijs|per liter|/\s*l|eenheidsprijs', low):
                    price = price or next((v for v in following if .5 <= v <= 5), None)
    if price and total and not liters:
        candidate = total / price
        if 1 <= candidate <= 250:
            liters = candidate
    if liters and total and not price:
        candidate = total / liters
        if .5 <= candidate <= 5:
            price = candidate
    if liters and price and not total:
        total = liters * price

    station = ''
    ignored = ('tankbon', 'receipt', 'factuur', 'betaalbewijs', 'transactie')
    for line in lines[:8]:
        if len(line) >= 3 and re.search(r'[A-Za-zÀ-ÿ]{3}', line) and not any(x in line.casefold() for x in ignored):
            station = line[:100]
            break
    date_value = ''
    for line in lines:
        match = re.search(r'\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b', line)
        if match:
            day, month, year = [int(x) for x in match.groups()]
            if year < 100:
                year += 2000
            try:
                date_value = datetime(year, month, day).date().isoformat()
                break
            except ValueError:
                pass
    found = sum(v is not None and v != '' for v in (liters, price, total, station, date_value))
    confidence = min(99, 28 + found * 14 + (15 if liters and price else 0))
    return {
        'liters': round(liters, 2) if liters is not None else None,
        'price_per_liter': round(price, 3) if price is not None else None,
        'total': round(total, 2) if total is not None else None,
        'station': station,
        'date': date_value,
        'confidence': confidence,
        'recognized_fields': found,
    }


def scan_receipt(data_url: str) -> dict[str, Any]:
    raw, mime = _image_data_url(data_url)
    suffix = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}[mime]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        with tempfile.NamedTemporaryFile(prefix='receipt_scan_', suffix=suffix, dir=DATA_DIR, delete=False) as handle:
            handle.write(raw)
            path = Path(handle.name)
        proc = subprocess.run(
            ['tesseract', str(path), 'stdout', '-l', 'nld+eng', '--psm', '6'],
            capture_output=True, text=True, timeout=25, check=False,
        )
        if proc.returncode != 0:
            raise ValueError('De tankbon kon niet worden herkend. Vul de waarden handmatig in.')
        result = parse_receipt_text(proc.stdout)
        if not result['recognized_fields']:
            raise ValueError('Geen bruikbare waarden op de tankbon gevonden.')
        return result
    except subprocess.TimeoutExpired:
        raise ValueError('Bonherkenning duurde te lang. Probeer een scherpere foto.')
    finally:
        if path:
            path.unlink(missing_ok=True)


def normalize_segment_type(value: Any) -> str:
    v = str(value or '').strip().lower()
    return v if v in {'business','private'} else ''


def known_places_all() -> list[dict[str, Any]]:
    with DB_LOCK, db() as con:
        return [dict(r) for r in con.execute('SELECT * FROM known_places ORDER BY name COLLATE NOCASE, id')]


def known_place_by_id(place_id: int | None) -> dict[str, Any] | None:
    if not place_id:
        return None
    with DB_LOCK, db() as con:
        row = con.execute('SELECT * FROM known_places WHERE id=?', (int(place_id),)).fetchone()
    return dict(row) if row else None


def match_known_place(lat: float | None, lon: float | None) -> dict[str, Any] | None:
    if lat is None or lon is None:
        return None
    best = None
    best_dist = None
    for p in known_places_all():
        d = haversine_m(float(lat), float(lon), float(p['latitude']), float(p['longitude']))
        if d <= max(30, int(p.get('radius_m') or 180)) and (best_dist is None or d < best_dist):
            best, best_dist = dict(p), d
    if best is not None:
        best['distance_m'] = round(float(best_dist or 0))
    return best


def save_known_place(payload: dict[str, Any], place_id: int | None = None) -> dict[str, Any]:
    name = str(payload.get('name') or '').strip()[:80]
    if not name:
        raise ValueError('Geef de bekende plek een naam, bijvoorbeeld Thuis of School.')
    lat, lon = to_float(payload.get('latitude')), to_float(payload.get('longitude'))
    if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise ValueError('Leg eerst een geldige locatie vast.')
    category = str(payload.get('category') or 'other').strip().lower()
    if category not in {'home','school','work','client','family','private','other'}:
        category = 'other'
    radius = int(max(40, min(1000, to_float(payload.get('radius_m')) or 180)))
    arrival = str(payload.get('arrival_trip_type') or 'ask').strip().lower()
    depart = str(payload.get('unknown_departure_trip_type') or 'ask').strip().lower()
    if arrival not in {'ask','business','private'}: arrival = 'ask'
    if depart not in {'ask','business','private'}: depart = 'ask'
    address_provided = 'address' in payload
    address = str(payload.get('address') or '').strip()[:240] if address_provided else None
    stamp = iso_local()
    with DB_LOCK, db() as con:
        if place_id:
            exists = con.execute('SELECT id,address FROM known_places WHERE id=?', (int(place_id),)).fetchone()
            if not exists: raise ValueError('Bekende plek niet gevonden.')
            if not address_provided:
                address = exists['address'] or ''
            con.execute('''UPDATE known_places SET name=?,category=?,latitude=?,longitude=?,radius_m=?,arrival_trip_type=?,unknown_departure_trip_type=?,address=?,updated_at=? WHERE id=?''',
                        (name,category,lat,lon,radius,arrival,depart,address,stamp,int(place_id)))
            pid=int(place_id)
            audit('update','known_place',pid,{'name':name,'category':category},con=con)
        else:
            cur=con.execute('''INSERT INTO known_places(name,category,latitude,longitude,radius_m,arrival_trip_type,unknown_departure_trip_type,address,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                            (name,category,lat,lon,radius,arrival,depart,address or None,stamp,stamp))
            pid=int(cur.lastrowid)
            audit('create','known_place',pid,{'name':name,'category':category},con=con)
        con.commit()
    place = known_place_by_id(pid) or {}
    if setting_bool('assistant_sync_zones', True):
        threading.Thread(target=sync_known_place_zone, args=(pid,), daemon=True).start()
    return place


def delete_known_place(place_id: int) -> None:
    zone_id = None
    with DB_LOCK, db() as con:
        row=con.execute('SELECT * FROM known_places WHERE id=?',(int(place_id),)).fetchone()
        if not row: return
        zone_id = row['ha_zone_id'] if 'ha_zone_id' in row.keys() else None
        con.execute('UPDATE trip_stops SET known_place_id=NULL WHERE known_place_id=?',(int(place_id),))
        con.execute('DELETE FROM known_places WHERE id=?',(int(place_id),))
        audit('delete','known_place',int(place_id),dict(row),con=con)
        con.commit()
    if zone_id and setting_bool('assistant_sync_zones', True):
        threading.Thread(target=delete_assistant_zone, args=(str(zone_id),), daemon=True).start()



def setting_bool(key: str, default: bool = False) -> bool:
    value = str(get_settings().get(key, '1' if default else '0')).strip().lower()
    return value in {'1', 'true', 'yes', 'on', 'aan'}


def setting_int(key: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(float(get_settings().get(key, default)))))
    except Exception:
        return default


def _assistant_dependencies() -> dict[str, Any]:
    return {
        'get_settings': get_settings,
        'setting_int': setting_int,
        'DB_LOCK': DB_LOCK,
        'db': db,
        'DIAGNOSTIC_LOCK': DIAGNOSTIC_LOCK,
        'iso_local': iso_local,
        'parse_dt': parse_dt,
        'APP_VERSION': APP_VERSION,
        'setting_bool': setting_bool,
        'latest_odometer_before': latest_odometer_before,
        'to_float': to_float,
        'known_place_by_id': known_place_by_id,
        'trip_type_label': trip_type_label,
        '_route_memory_suggestion': _route_memory_suggestion,
        'audit': audit,
        'google_reverse_geocode': google_reverse_geocode,
        'haversine_m': haversine_m,
        'normalize_segment_type': normalize_segment_type,
        'now_local': now_local,
        'active_business_trip': active_business_trip,
        'get_route_distance': get_route_distance,
        '_insert_trip_stop': _insert_trip_stop,
        'add_business_stop': add_business_stop,
        'publish_sensors_async': publish_sensors_async,
        'remember_segment': remember_segment,
        'validate_odometer': validate_odometer,
        'ha_post': ha_post,
        '_ha_ws_open': _ha_ws_open,
        'match_known_place': match_known_place,
        'location_from_entity': location_from_entity,
        'sync_all_known_place_zones': sync_all_known_place_zones,
        '_assistant_action_listener': _assistant_action_listener,
        '_assistant_arrival_destination_distance': _assistant_arrival_destination_distance,
        '_assistant_arrival_effective_destination': _assistant_arrival_effective_destination,
        '_assistant_arrival_effective_origin': _assistant_arrival_effective_origin,
        '_assistant_arrival_origin_coords': _assistant_arrival_origin_coords,
        '_assistant_location_worker': _assistant_location_worker,
        '_assistant_suggestion': _assistant_suggestion,
        '_complete_assistant_arrival': _complete_assistant_arrival,
        '_process_assistant_location': _process_assistant_location,
        'advance_draft_route': advance_draft_route,
        'arrival_proposal': arrival_proposal,
        'assistant_arrivals': assistant_arrivals,
        'assistant_config': assistant_config,
        'assistant_runtime_public': assistant_runtime_public,
        'assistant_state_get': assistant_state_get,
        'assistant_state_set': assistant_state_set,
        'calibration_vehicle': calibration_vehicle,
        'complete_assistant_arrival': complete_assistant_arrival,
        'confirm_assistant_arrival': confirm_assistant_arrival,
        'correct_assistant_arrival_destination': correct_assistant_arrival_destination,
        'correct_assistant_arrival_route': correct_assistant_arrival_route,
        'create_assistant_arrival': create_assistant_arrival,
        'diagnostic_event': diagnostic_event,
        'diagnostic_report': diagnostic_report,
        'dismiss_assistant_arrival': dismiss_assistant_arrival,
        'distance_calibration': distance_calibration,
        'learn_distance': learn_distance,
        'preview_assistant_arrival_destination': preview_assistant_arrival_destination,
        'preview_assistant_arrival_route': preview_assistant_arrival_route,
        'province_allowed_for_push': province_allowed_for_push,
        'reset_trip_distance_tracking': reset_trip_distance_tracking,
        'send_active_trip_stop_notification': send_active_trip_stop_notification,
        'send_assistant_notification': send_assistant_notification,
        'send_assistant_test_notification': send_assistant_test_notification,
        'track_active_trip_distance': track_active_trip_distance,
        'trip_distance_tracking_public': trip_distance_tracking_public,
    }


def assistant_config() -> dict[str, Any]:
    return assistant.assistant_config(dependencies=_assistant_dependencies())



def assistant_state_get(key: str, default: Any=None) -> Any:
    return assistant.assistant_state_get(key, default, dependencies=_assistant_dependencies())



def assistant_state_set(key: str, value: Any) -> None:
    return assistant.assistant_state_set(key, value, dependencies=_assistant_dependencies())



DIAGNOSTIC_LOCK = threading.Lock()


@administration_serialized
def diagnostic_event(event: str, **details: Any) -> None:
    return assistant.diagnostic_event(event, **details, dependencies=_assistant_dependencies())



def diagnostic_report() -> dict[str, Any]:
    return assistant.diagnostic_report(dependencies=_assistant_dependencies())



def calibration_vehicle() -> str:
    return assistant.calibration_vehicle(dependencies=_assistant_dependencies())



def distance_calibration() -> dict[str, Any]:
    return assistant.distance_calibration(dependencies=_assistant_dependencies())



def learn_distance(source: str, gps_km: float, actual_km: float, samples: int, checked: bool, *, con: sqlite3.Connection) -> None:
    return assistant.learn_distance(source, gps_km, actual_km, samples, checked, con=con, dependencies=_assistant_dependencies())



def advance_draft_route(runtime: dict[str, Any], lat: float, lon: float, accuracy: float | None, now: datetime) -> None:
    return assistant.advance_draft_route(runtime, lat, lon, accuracy, now, dependencies=_assistant_dependencies())



def arrival_proposal(row: dict[str, Any]) -> dict[str, Any]:
    return assistant.arrival_proposal(row, dependencies=_assistant_dependencies())



def zone_icon(category: str) -> str:
    return {
        'home': 'mdi:home',
        'school': 'mdi:school',
        'work': 'mdi:briefcase',
        'client': 'mdi:account-tie',
        'family': 'mdi:account-group',
        'private': 'mdi:heart',
        'other': 'mdi:map-marker',
    }.get(str(category or 'other'), 'mdi:map-marker')


def assistant_zone_name(place: dict[str, Any]) -> str:
    return f"RT {str(place.get('name') or 'Plek')[:70]}"


def sync_known_place_zone(place_id: int) -> None:
    place = known_place_by_id(place_id)
    if not place:
        return
    try:
        zones = ha_ws_command({'type': 'zone/list'}) or []
        stored_id = str(place.get('ha_zone_id') or '')
        existing = next((z for z in zones if str(z.get('id') or '') == stored_id), None) if stored_id else None
        if not existing:
            wanted_name = assistant_zone_name(place)
            existing = next((z for z in zones if str(z.get('name') or '') == wanted_name), None)
        fields = {
            'name': assistant_zone_name(place),
            'latitude': float(place['latitude']),
            'longitude': float(place['longitude']),
            'radius': float(max(50, int(place.get('radius_m') or 180))),
            'passive': True,
            'icon': zone_icon(str(place.get('category') or 'other')),
        }
        if existing:
            zone_id = str(existing.get('id') or '')
            result = ha_ws_command({'type': 'zone/update', 'zone_id': zone_id, **fields}) or existing
        else:
            result = ha_ws_command({'type': 'zone/create', **fields}) or {}
            zone_id = str(result.get('id') or '')
        if not zone_id:
            zone_id = str(result.get('id') or '')
        with DB_LOCK, db() as con:
            con.execute(
                'UPDATE known_places SET ha_zone_id=?,ha_zone_synced_at=?,ha_zone_error=NULL WHERE id=?',
                (zone_id or None, iso_local(), int(place_id))
            )
            con.commit()
    except Exception as exc:
        with DB_LOCK, db() as con:
            con.execute(
                'UPDATE known_places SET ha_zone_error=? WHERE id=?',
                (str(exc)[:300], int(place_id))
            )
            con.commit()


def sync_all_known_place_zones() -> dict[str, int]:
    ok = 0
    failed = 0
    for place in known_places_all():
        sync_known_place_zone(int(place['id']))
        refreshed = known_place_by_id(int(place['id'])) or {}
        if refreshed.get('ha_zone_error'):
            failed += 1
        else:
            ok += 1
    return {'ok': ok, 'failed': failed}


def delete_assistant_zone(zone_id: str) -> None:
    try:
        ha_ws_command({'type': 'zone/delete', 'zone_id': str(zone_id)})
    except Exception:
        pass


def latest_odometer_before(created_at: str | None) -> float | None:
    if not created_at:
        return current_odometer(rows_events())
    with DB_LOCK, db() as con:
        row = con.execute(
            'SELECT odometer FROM events WHERE created_at<=? ORDER BY created_at DESC,id DESC LIMIT 1',
            (created_at,)
        ).fetchone()
    return float(row['odometer']) if row else None


def assistant_arrivals(limit: int=12, include_done: bool=False) -> list[dict[str, Any]]:
    return assistant.assistant_arrivals(limit, include_done, dependencies=_assistant_dependencies())



def assistant_runtime_public() -> dict[str, Any]:
    return assistant.assistant_runtime_public(dependencies=_assistant_dependencies())



def _assistant_suggestion(origin_place_id: int | None, dest_place_id: int | None, lat: float, lon: float) -> dict[str, Any]:
    return assistant._assistant_suggestion(origin_place_id, dest_place_id, lat, lon, dependencies=_assistant_dependencies())



def create_assistant_arrival(origin_place_id: int | None, destination_place_id: int | None, lat: float, lon: float, accuracy: float | None, departure_at: str | None, destination_label: str='', route_snapshot: dict[str, Any] | None=None) -> dict[str, Any] | None:
    return assistant.create_assistant_arrival(origin_place_id, destination_place_id, lat, lon, accuracy, departure_at, destination_label, route_snapshot, dependencies=_assistant_dependencies())



@administration_serialized
def confirm_assistant_arrival(arrival_id: int, trip_type: str, source: str='app') -> dict[str, Any]:
    return assistant.confirm_assistant_arrival(arrival_id, trip_type, source, dependencies=_assistant_dependencies())



def dismiss_assistant_arrival(arrival_id: int) -> None:
    return assistant.dismiss_assistant_arrival(arrival_id, dependencies=_assistant_dependencies())



def _assistant_arrival_effective_destination(r: dict[str, Any]) -> dict[str, Any]:
    return assistant._assistant_arrival_effective_destination(r, dependencies=_assistant_dependencies())



def _assistant_arrival_effective_origin(r: dict[str, Any]) -> dict[str, Any]:
    return assistant._assistant_arrival_effective_origin(r, dependencies=_assistant_dependencies())



def _assistant_arrival_origin_coords(r: dict[str, Any]) -> tuple[float, float] | None:
    return assistant._assistant_arrival_origin_coords(r, dependencies=_assistant_dependencies())



def _assistant_arrival_destination_distance(r: dict[str, Any], arrival_id: int, dest_lat: float, dest_lon: float) -> dict[str, Any]:
    return assistant._assistant_arrival_destination_distance(r, arrival_id, dest_lat, dest_lon, dependencies=_assistant_dependencies())



def preview_assistant_arrival_destination(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant.preview_assistant_arrival_destination(arrival_id, payload, dependencies=_assistant_dependencies())



def correct_assistant_arrival_destination(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant.correct_assistant_arrival_destination(arrival_id, payload, dependencies=_assistant_dependencies())



def preview_assistant_arrival_route(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant.preview_assistant_arrival_route(arrival_id, payload, dependencies=_assistant_dependencies())



def correct_assistant_arrival_route(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant.correct_assistant_arrival_route(arrival_id, payload, dependencies=_assistant_dependencies())



def complete_assistant_arrival(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant.complete_assistant_arrival(arrival_id, payload, dependencies=_assistant_dependencies())



def _complete_assistant_arrival(arrival_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return assistant._complete_assistant_arrival(arrival_id, payload, dependencies=_assistant_dependencies())



def province_allowed_for_push(lat: float, lon: float) -> tuple[bool, str, dict[str, Any]]:
    return assistant.province_allowed_for_push(lat, lon, dependencies=_assistant_dependencies())



def trip_distance_tracking_public() -> dict[str, Any]:
    result = assistant.trip_distance_tracking_public(dependencies=_assistant_dependencies())
    trip = active_business_trip()
    if trip and trip.get('stops'):
        measure = odometer_control.trip_measurement(SimpleNamespace(**globals()), trip, trip['stops'][-1]['odometer'])
        result.update(trip_start_odometer=trip['stops'][0]['odometer'],
                      gps_total_km=measure['gps_km'], gps_partial_km=measure['gps_partial_km'],
                      gps_missing=measure['gps_missing'], gps_incomplete=measure['gps_incomplete'])
    return result



def reset_trip_distance_tracking(trip: dict[str, Any] | None=None) -> None:
    return assistant.reset_trip_distance_tracking(trip, dependencies=_assistant_dependencies())



@administration_serialized
def track_active_trip_distance(loc: dict[str, Any], cfg: dict[str, Any]) -> None:
    return assistant.track_active_trip_distance(loc, cfg, dependencies=_assistant_dependencies())



def send_active_trip_stop_notification(trip: dict[str, Any], tracked_m: float, province: str, geo: dict[str, Any]) -> bool:
    return assistant.send_active_trip_stop_notification(trip, tracked_m, province, geo, dependencies=_assistant_dependencies())



def send_assistant_notification(item: dict[str, Any]) -> bool:
    return assistant.send_assistant_notification(item, dependencies=_assistant_dependencies())



def send_assistant_test_notification() -> None:
    return assistant.send_assistant_test_notification(dependencies=_assistant_dependencies())



def _assistant_action_listener() -> None:
    return assistant._assistant_action_listener(dependencies=_assistant_dependencies())



@administration_serialized
def _process_assistant_location(loc: dict[str, Any], cfg: dict[str, Any]) -> None:
    return assistant._process_assistant_location(loc, cfg, dependencies=_assistant_dependencies())



def _assistant_location_worker() -> None:
    return assistant._assistant_location_worker(dependencies=_assistant_dependencies())



def start_assistant_threads() -> None:
    threading.Thread(target=_report_address_worker, daemon=True, name='rit-tank-addresses').start()
    threading.Thread(target=_assistant_location_worker, daemon=True, name='rit-tank-location').start()
    threading.Thread(target=_assistant_action_listener, daemon=True, name='rit-tank-actions').start()
    if setting_bool('assistant_sync_zones', True):
        threading.Thread(target=sync_all_known_place_zones, daemon=True, name='rit-tank-zones').start()
    threading.Thread(target=_daily_reports_worker, daemon=True, name='rit-tank-daily').start()
    threading.Thread(target=_backup_worker, daemon=True, name='rit-tank-backup').start()


def _trips_dependencies() -> dict[str, Any]:
    return {
        'distance_segment_snapshot': distance_segment_snapshot,
        'db': db,
        'DB_LOCK': DB_LOCK,
        'haversine_m': haversine_m,
        'match_known_place': match_known_place,
        'known_place_by_id': known_place_by_id,
        'to_float': to_float,
        'normalize_segment_type': normalize_segment_type,
        'iso_local': iso_local,
        'parse_dt': parse_dt,
        'now_local': now_local,
        'validate_odometer': validate_odometer,
        'google_reverse_geocode': google_reverse_geocode,
        'audit': audit,
        'reset_trip_distance_tracking': reset_trip_distance_tracking,
        'publish_sensors_async': publish_sensors_async,
        'assistant_state_get': assistant_state_get,
        'assistant_state_set': assistant_state_set,
        'learn_distance': learn_distance,
        'trip_location_details': trip_location_details,
        'confirmed_correction_address': confirmed_correction_address,
        'dutch_date': dutch_date,
        'period_bounds': period_bounds,
    }


def _route_memory_suggestion(origin_place_id: int | None, dest_lat: float, dest_lon: float) -> dict[str, Any] | None:
    return trips._route_memory_suggestion(origin_place_id, dest_lat, dest_lon, dependencies=_trips_dependencies())

def suggest_segment(origin_stop: dict[str, Any] | None, dest_lat: float, dest_lon: float) -> dict[str, Any]:
    return trips.suggest_segment(origin_stop, dest_lat, dest_lon, dependencies=_trips_dependencies())

def remember_segment(origin_stop: dict[str, Any], destination_point: dict[str, Any], trip_type: str, *, con: sqlite3.Connection | None = None) -> None:
    return trips.remember_segment(origin_stop, destination_point, trip_type, con=con, dependencies=_trips_dependencies())

def trip_type_label(value: str) -> str:
    return trips.trip_type_label(value)

def active_business_trip() -> dict[str, Any] | None:
    return trips.active_business_trip(dependencies=_trips_dependencies())

def _trip_point_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return trips._trip_point_payload(payload, dependencies=_trips_dependencies())

def _insert_trip_stop(con: sqlite3.Connection, trip_id: int, point: dict[str, Any], sequence_no: int, event_note: str,
                      segment_trip_type: str = '', suggestion: dict[str, Any] | None = None,
                      destination_audit: dict[str, Any] | None = None) -> int:
    return trips._insert_trip_stop(
        con, trip_id, point, sequence_no, event_note, segment_trip_type, suggestion,
        destination_audit, dependencies=_trips_dependencies(),
    )

def start_business_trip(payload: dict[str, Any]) -> dict[str, Any]:
    return trips.start_business_trip(payload, dependencies=_trips_dependencies())

def add_business_stop(payload: dict[str, Any], *, finish: bool = False, destination_audit: dict[str, Any] | None = None) -> dict[str, Any]:
    return trips.add_business_stop(
        payload, finish=finish, destination_audit=destination_audit,
        dependencies=_trips_dependencies(),
    )

def business_trip_by_id(trip_id: int) -> dict[str, Any] | None:
    return trips.business_trip_by_id(trip_id, dependencies=_trips_dependencies())

def enrich_business_trip(trip: dict[str, Any], stops: list[dict[str, Any]], resolve: bool = True) -> dict[str, Any]:
    return trips.enrich_business_trip(trip, stops, resolve, dependencies=_trips_dependencies())

def business_trips_raw() -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    return trips.business_trips_raw(dependencies=_trips_dependencies())

def business_stats_for_period(period: str) -> dict[str, Any]:
    return trips.business_stats_for_period(period, dependencies=_trips_dependencies())

def recent_business_trips(period: str, limit: int = 12) -> list[dict[str, Any]]:
    return trips.recent_business_trips(period, limit, dependencies=_trips_dependencies())

def business_trips_for_period(period: str) -> list[dict[str, Any]]:
    return trips.business_trips_for_period(period, dependencies=_trips_dependencies())

try:
    from . import pdf_report, report_validation, receipt_archive, oil_history
except ImportError:
    import pdf_report
    import receipt_archive
    import report_validation
    import oil_history

try:
    from . import smart_insights
except ImportError:
    import smart_insights

_pdf_text = pdf_report._pdf_text
_pdf_escape = pdf_report._pdf_escape
_SimplePdfPage = pdf_report._SimplePdfPage
_build_pdf = pdf_report._build_pdf

def _report_dependencies() -> dict[str, Any]:
    return {'get_settings': get_settings, 'now_local': now_local, 'period_bounds': period_bounds,
            'business_trips_raw': business_trips_raw, 'enrich_business_trip': enrich_business_trip,
            'parse_dt': parse_dt, 'period_label': period_label,
            'known_place_by_id': known_place_by_id, 'cached_report_address': cached_report_address}


def business_report(period='month', year=None, month=None):
    return pdf_report.build_business_report(period, year, month, dependencies=_report_dependencies())


def business_report_validation(report):
    with DB_LOCK, db() as con:
        result = report_validation.review(report, con)
    return {'status': result['status'],
            'period': {'label': report['label'],
                       'start': report['period_start'].isoformat() if report['period_start'] else None,
                       'end': report['period_end'].isoformat() if report['period_end'] else None},
            'summary': {key: result[key] for key in ('row_count', 'business_km', 'errors', 'warnings', 'clean_rows', 'clean_trips', 'trip_count')} | {
                'reimbursement': pdf_report.format_decimal_plain(sum((r['reimbursement'] for r in report['rows']), Decimal('0'))),
                'km_reimbursement_rate': pdf_report.format_decimal_plain(report['rate'])},
            'issues': result['issues'], 'reviewed': result['reviewed'], 'history': result['history']}


class ReportValidationError(ValueError):
    def __init__(self, validation):
        self.validation = validation
        self.status_code = 422 if validation['status'] == 'error' else 409
        super().__init__('Corrigeer eerst de fouten voordat je de zakelijke kilometerdeclaratie genereert.'
                         if self.status_code == 422 else 'Bevestig eerst expliciet de aandachtspunten voordat je exporteert.')


def checked_business_report(period='month', year=None, month=None, allow_warnings=False):
    report = business_report(period, year, month)
    validation = business_report_validation(report)
    if validation['status'] == 'error' or (validation['status'] == 'warning' and allow_warnings is not True):
        raise ReportValidationError(validation)
    return report


def business_pdf(period: str = 'month', year: str | None = None, month: str | None = None,
                 preview: bool = False, *, report=None) -> Any:
    return pdf_report.business_pdf(period, year, month, preview, dependencies=_report_dependencies(), report=report)


def edit_business_trip(trip_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    return trips.edit_business_trip(trip_id, payload, dependencies=_trips_dependencies())

def delete_business_trip(trip_id: int) -> None:
    return trips.delete_business_trip(trip_id, dependencies=_trips_dependencies())

def delete_event(event_id: int) -> None:
    with DB_LOCK, db() as con:
        row=con.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
        if row:
            if row['source_kind'] == 'administration_baseline':
                raise ValueError('Het startpunt van de administratie kan niet worden verwijderd.')
            snapshot=dict(row); receipt=str(snapshot.get('receipt_path') or '')
            # Explicitly deleting the fuel entry must not leave a phantom stop.
            if row['type'] == 'fuel':
                con.execute('DELETE FROM trip_stops WHERE fuel_event_id=?', (event_id,))
            con.execute('DELETE FROM events WHERE id=?',(event_id,)); audit('delete','event',event_id,snapshot,con=con); con.commit()
            if receipt:
                try: (RECEIPT_DIR/Path(receipt).name).unlink(missing_ok=True)
                except Exception: pass
    publish_sensors_async()

def period_bounds(period: str, ref: datetime | None = None) -> tuple[datetime, datetime]:
    n = (ref or now_local()).astimezone(tz())
    if period == 'day':
        start = n.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif period == 'week':
        start = (n - timedelta(days=n.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=7)
    elif period == 'year':
        start = n.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        end = start.replace(year=start.year + 1)
    else:
        start = n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    return start, end


def event_dt(row: dict[str, Any]) -> datetime:
    return parse_dt(row['created_at'])


def stats_for_period(period: str, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    rows = rows if rows is not None else rows_events()
    start, end = period_bounds(period)
    selected = [r for r in rows if start <= event_dt(r) < end]
    km = sum(float(r.get('delta_km') or 0) for r in selected)
    fuels = [r for r in selected if r['type'] == 'fuel']
    liters = sum(float(r.get('liters') or 0) for r in fuels)
    cost = sum(float(r.get('cost') or 0) for r in fuels)
    avg_price = cost / liters if liters > 0 else None
    # Do not derive consumption from a period containing an untrusted odometer leg.
    unreliable = any(r.get('distance_unreliable') for r in selected)
    l100 = liters / km * 100 if km > 0 and liters > 0 and not unreliable else None
    cost100 = cost / km * 100 if km > 0 and cost > 0 and not unreliable else None
    return {
        'period': period,
        'label': period_label(period, start),
        'start': start.isoformat(),
        'end': end.isoformat(),
        'km': round(km, 1),
        'liters': round(liters, 2),
        'cost': round(cost, 2),
        'avg_price': round(avg_price, 3) if avg_price is not None else None,
        'l100': round(l100, 2) if l100 is not None else None,
        'cost100': round(cost100, 2) if cost100 is not None else None,
        'fuel_count': len(fuels),
    }


def period_label(period: str, start: datetime) -> str:
    if period == 'day':
        return start.strftime('%d-%m-%Y')
    if period == 'week':
        return f'Week {start.isocalendar().week}'
    if period == 'year':
        return str(start.year)
    months = ['januari','februari','maart','april','mei','juni','juli','augustus','september','oktober','november','december']
    return f'{months[start.month-1]} {start.year}'


def full_tank_cycles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fuel_rows = [r for r in rows if r['type'] == 'fuel']
    cycles: list[dict[str, Any]] = []
    previous_full_idx = None
    for idx, row in enumerate(fuel_rows):
        if row.get('kilometer_conflict'):
            # A disputed receipt cannot contribute fuel or span a consumption cycle.
            previous_full_idx = None
            continue
        if not int(row.get('full_tank') or 0):
            continue
        if previous_full_idx is not None:
            prev = fuel_rows[previous_full_idx]
            km = float(row['odometer']) - float(prev['odometer'])
            liters = sum(float(x.get('liters') or 0) for x in fuel_rows[previous_full_idx + 1: idx + 1])
            cost = sum(float(x.get('cost') or 0) for x in fuel_rows[previous_full_idx + 1: idx + 1])
            purchases = fuel_rows[previous_full_idx + 1:idx + 1]
            ordered = all(b['odometer'] >= a['odometer'] for a, b in
                          zip(fuel_rows[previous_full_idx:idx], purchases))
            if km > 0 and liters > 0 and ordered and all(float(p.get('liters') or 0) > 0 for p in purchases):
                cycles.append({
                    'priced': all(float(p.get('price_per_liter') or 0) > 0 for p in purchases),
                    'start': prev['created_at'],
                    'end': row['created_at'],
                    'km': round(km, 1),
                    'liters': round(liters, 2),
                    'cost': round(cost, 2),
                    'l100': round(liters / km * 100, 2),
                    'cost100': round(cost / km * 100, 2) if cost > 0 else None,
                })
        previous_full_idx = idx
    return cycles


def full_tank_period_average(period: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    start, end = period_bounds(period)
    cycles = [c for c in full_tank_cycles(rows) if start <= parse_dt(c['end']) < end]
    if not cycles:
        return None
    km = sum(c['km'] for c in cycles)
    liters = sum(c['liters'] for c in cycles)
    cost = sum(c['cost'] for c in cycles)
    return {
        'km': round(km, 1),
        'liters': round(liters, 2),
        'l100': round(liters / km * 100, 2) if km > 0 else None,
        'cost100': round(cost / km * 100, 2) if km > 0 else None,
        'cycles': len(cycles),
    }


def chart_for_period(period: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    start, end = period_bounds(period)
    selected = [r for r in rows if start <= event_dt(r) < end]
    cycles = full_tank_cycles(rows)
    buckets: list[dict[str, Any]] = []

    def add_bucket(label: str, bs: datetime, be: datetime):
        subset = [r for r in selected if bs <= event_dt(r) < be]
        km = sum(float(r.get('delta_km') or 0) for r in subset)
        fuels = [r for r in subset if r['type'] == 'fuel']
        liters = sum(float(r.get('liters') or 0) for r in fuels)
        cost = sum(float(r.get('cost') or 0) for r in fuels)
        bc = [c for c in cycles if bs <= parse_dt(c['end']) < be]
        ckm = sum(float(c['km']) for c in bc)
        cl = sum(float(c['liters']) for c in bc)
        l100 = cl / ckm * 100 if ckm > 0 and cl > 0 else None
        buckets.append({
            'label': label, 'km': round(km,1), 'liters': round(liters,2),
            'cost': round(cost,2), 'l100': round(l100,2) if l100 is not None else None
        })

    if period == 'day':
        for h in range(0, 24, 4):
            bs = start + timedelta(hours=h)
            add_bucket(f'{h:02d}', bs, bs + timedelta(hours=4))
    elif period == 'week':
        names = ['Ma','Di','Wo','Do','Vr','Za','Zo']
        for i in range(7):
            bs = start + timedelta(days=i)
            add_bucket(names[i], bs, bs + timedelta(days=1))
    elif period == 'year':
        names = ['Jan','Feb','Mrt','Apr','Mei','Jun','Jul','Aug','Sep','Okt','Nov','Dec']
        for month in range(1, 13):
            bs = start.replace(month=month, day=1)
            be = (bs.replace(year=bs.year+1, month=1) if month == 12 else bs.replace(month=month+1))
            add_bucket(names[month-1], bs, be)
    else:
        days = (end - start).days
        for i in range(days):
            bs = start + timedelta(days=i)
            add_bucket(str(i+1), bs, bs + timedelta(days=1))
    return buckets

def current_odometer(rows: list[dict[str, Any]]) -> float | None:
    return next((float(r['odometer']) for r in reversed(rows)
                 if not r.get('kilometer_conflict')), None)


def recent_stations(rows: list[dict[str, Any]]) -> list[str]:
    seen = set()
    out = []
    for r in reversed(rows):
        s = str(r.get('station') or '').strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
        if len(out) >= 8:
            break
    return out



def station_details_for_row(row: dict[str, Any]) -> dict[str, Any]:
    place_id = str(row.get('place_id') or '').strip()
    manual = str(row.get('station') or '').strip()
    lat, lon = to_float(row.get('latitude')), to_float(row.get('longitude'))
    if place_id:
        details = google_place_details(place_id)
        if details:
            return {
                'name': details.get('name') or 'Tankstation',
                'address': details.get('address') or '',
                'google_maps_uri': details.get('google_maps_uri') or '',
                'source': 'google',
            }
        maps = f'https://www.google.com/maps/search/?api=1&query={lat},{lon}&query_place_id={quote(place_id, safe="")}' if lat is not None and lon is not None else ''
        return {'name': 'Google tankstation', 'address': '', 'google_maps_uri': maps, 'source': 'google'}
    maps = ''
    if lat is not None and lon is not None:
        maps = f'https://www.google.com/maps/search/?api=1&query={lat},{lon}'
    return {'name': manual or ('Tanklocatie' if maps else ''), 'address': '', 'google_maps_uri': maps, 'source': 'manual'}


def enrich_recent(rows: list[dict[str, Any]], limit: int = 30) -> list[dict[str, Any]]:
    out = serialize_recent(rows, limit)
    for item in out:
        if item['type'] == 'fuel':
            d = station_details_for_row(item)
            item['station_display'] = d['name']
            item['station_address'] = d['address']
            item['google_maps_uri'] = d['google_maps_uri']
    return out


def station_stats_for_period(period: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    start, end = period_bounds(period)
    fuels = [r for r in rows if r['type'] == 'fuel' and start <= event_dt(r) < end]
    groups: dict[str, dict[str, Any]] = {}
    for r in fuels:
        place_id = str(r.get('place_id') or '').strip()
        manual = str(r.get('station') or '').strip()
        lat, lon = to_float(r.get('latitude')), to_float(r.get('longitude'))
        if place_id:
            key = 'g:' + place_id
        elif manual:
            key = 'm:' + manual.casefold()
        elif lat is not None and lon is not None:
            key = f'c:{lat:.4f},{lon:.4f}'
        else:
            key = 'unknown'
        g = groups.setdefault(key, {
            'place_id': place_id, 'manual': manual, 'count': 0, 'liters': 0.0,
            'cost': 0.0, 'latitude': lat, 'longitude': lon, 'last': r['created_at']
        })
        g['count'] += 1
        g['liters'] += float(r.get('liters') or 0)
        g['cost'] += float(r.get('cost') or 0)
        if r['created_at'] > g['last']:
            g['last'] = r['created_at']
    out = []
    for g in groups.values():
        fake = {'place_id': g['place_id'], 'station': g['manual'], 'latitude': g['latitude'], 'longitude': g['longitude']}
        d = station_details_for_row(fake)
        liters = g['liters']
        out.append({
            'name': d['name'] or 'Onbekend tankstation', 'address': d['address'],
            'google_maps_uri': d['google_maps_uri'], 'count': g['count'],
            'liters': round(liters,2), 'cost': round(g['cost'],2),
            'avg_price': round(g['cost']/liters,3) if liters > 0 else None,
            'last': g['last'],
        })
    out.sort(key=lambda x: (-x['count'], -x['cost']))
    return out[:12]


def overall_full_tank_average(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    cycles = full_tank_cycles(rows)
    if not cycles:
        return None
    km = sum(float(c['km']) for c in cycles)
    liters = sum(float(c['liters']) for c in cycles)
    cost = sum(float(c['cost']) for c in cycles)
    return {
        'km': round(km,1), 'liters': round(liters,2), 'cycles': len(cycles),
        'l100': round(liters/km*100,2) if km > 0 else None,
        'cost100': round(cost/km*100,2) if km > 0 else None,
    }

def serialize_recent(rows: list[dict[str, Any]], limit: int = 30) -> list[dict[str, Any]]:
    out = []
    visible = [r for r in rows if str(r.get('source_kind') or '') not in {'business', 'administration_baseline'}]
    for r in reversed(visible[-limit:]):
        dt = event_dt(r)
        item = dict(r)
        item['date_label'] = dt.strftime('%d-%m-%Y')
        item['time_label'] = dt.strftime('%H:%M')
        item['delta_km'] = round(float(item.get('delta_km') or 0), 1)
        item['cost'] = round(float(item.get('cost') or 0), 2)
        out.append(item)
    return out


def live_smart_insights(cycles: list[dict[str, Any]], settings: dict[str, Any],
                        odometer: float | None, finance_month: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read-only derived cards; never alter stored trip, fuel or oil history."""
    with DB_LOCK, db() as con:
        entries = oil_history.list_entries(con)
        checks = oil_history.list_checks(con)
    now = now_local()
    oil = smart_insights.oil_guidance(entries, checks, odometer, now.date())
    last_ok = next((c for c in checks if c['level_status']=='normal' and c['checked_on']<=now.date().isoformat()), None)
    oil['last_ok_date'] = last_ok['checked_on'] if last_ok else None
    oil['since_ok_km'] = (round(odometer-last_ok['odometer'],1)
                          if last_ok and odometer is not None and odometer>=last_ok['odometer'] else None)
    oil['warning_label'] = oil_history.OIL_LEVEL_CHOICES.get(oil.get('warning_status'))
    try:
        rate = max(0.0, float(str(settings.get('km_reimbursement_rate', '0.25')).replace(',', '.')))
        if not math.isfinite(rate):
            rate = 0.0
    except (ValueError, TypeError):
        rate = 0.0
    # Use complete cycles measured inside this calendar year. A crossing
    # cycle has no verified split of litres or cost at midnight on January 1.
    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    measured = [c for c in cycles if parse_dt(c['end']) <= now]
    annual = [c for c in measured if parse_dt(c['start']) >= year_start]
    finances = smart_insights.finance_overview(
        business_trips_raw(), [c for c in measured if c['priced']], rate,
        now, finance_month, parse_dt, annual_cycles=[c for c in annual if c['priced']])
    liters = sum(c['liters'] for c in annual)
    finances['year']['km_per_liter'] = sum(c['km'] for c in annual) / liters if liters else None
    return oil, finances


def summary(period: str = 'month', finance_month: str | None = None) -> dict[str, Any]:
    if period not in {'day','week','month','year'}:
        period = 'month'
    rows = rows_events()
    settings = get_settings()
    latest_fuel = next((r for r in reversed(rows) if r['type'] == 'fuel'), None)
    cycles = full_tank_cycles(rows)
    full_avg = full_tank_period_average(period, rows)
    capacity = to_float(settings.get('tank_capacity_l'))
    trusted = smart_insights.range_cycles(cycles)
    estimate = smart_insights.fuel_estimate(rows, trusted, capacity)
    odo = current_odometer(rows)
    latest_full = next((r for r in reversed(rows) if r['type'] == 'fuel' and int(r.get('full_tank') or 0) and not r.get('kilometer_conflict')), None)
    reason = ''
    if not capacity:
        reason = 'Vul de tankinhoud in bij Instellingen'
    elif latest_full is None:
        reason = 'Registreer een volle tank zonder kilometerconflict.'
    elif not trusted:
        reason = 'Een volledige tankcyclus met geldige afstand ontbreekt.'
    elif estimate is None:
        reason = 'Controleer de kilometerstanden en deelbeurten sinds de volle tank.'
    standalone = standalone_config()
    oil_insight, finances = live_smart_insights(cycles, settings, odo, finance_month)
    since_full_km = None
    if odo is not None and latest_full is not None:
        since_full_km = max(0.0, odo - float(latest_full['odometer']))
    return {
        'settings': settings,
        'app': {
            'version': APP_VERSION,
            'places_enabled': bool(places_key()),
            'places_radius_m': places_radius_m(),
            'places_max_results': places_max_results(),
            'standalone_enabled': standalone['enabled'],
            'standalone_ready': standalone['ready'],
            'backup': backup_status(),
        },
        'fuel_estimate': estimate,
        'fuel_reason': reason,
        'fuel_history': enrich_recent([r for r in rows if r['type'] == 'fuel'], len(rows)),
        'excluded_fills': [c['end'] for c in cycles if c not in trusted],
        'fuel_outlier': bool(cycles and cycles[-1] not in trusted),
        'oil_insight': oil_insight,
        'monthly_finance': finances['monthly'],
        'annual_finance': finances['year'],
        'finance_navigation': finances['navigation'],
        'period': stats_for_period(period, rows),
        'period_full_tank': full_avg,
        'overall_full_tank': overall_full_tank_average(rows),
        'current_odometer': odo,
        'administration_km': round(sum(float(r.get('delta_km') or 0) for r in rows), 1),
        'since_full_km': round(since_full_km,1) if since_full_km is not None else None,
        'chart': chart_for_period(period, rows),
        'recent': enrich_recent(rows),
        'station_stats': station_stats_for_period(period, rows),
        'recent_stations': recent_stations(rows),
        'latest_fuel': latest_fuel,
        'latest_full_cycle': cycles[-1] if cycles else None,
        'total_events': len([r for r in rows if str(r.get('source_kind') or '') not in {'business', 'administration_baseline'}]),
        'has_events': bool(rows),
        'business': {
            'period': business_stats_for_period(period),
            'year': business_stats_for_period('year'),
            'active_trip': active_business_trip(),
            'odometer_suggestion': trip_distance_tracking_public(),
            'calibration': distance_calibration(),
            'recent_trips': recent_business_trips(period),
            'audit': recent_audit(24),
            'known_places': known_places_all(),
            'assistant': {
                'config': assistant_config(),
                'runtime': assistant_runtime_public(),
                'pending': assistant_arrivals(8),
            },
        },
    }

def ha_post_state(entity_id: str, state: Any, attrs: dict[str, Any]) -> None:
    return home_assistant.ha_post_state(entity_id, state, attrs)


def publish_sensors() -> None:
    return home_assistant.publish_sensors(dependencies={
        'rows_events': rows_events,
        'get_settings': get_settings,
        'sanitize_prefix': sanitize_prefix,
        'load_options': load_options,
        'current_odometer': current_odometer,
        'stats_for_period': stats_for_period,
        'full_tank_period_average': full_tank_period_average,
        'overall_full_tank_average': overall_full_tank_average,
        'business_stats_for_period': business_stats_for_period,
        'active_business_trip': active_business_trip,
        'ha_post_state': ha_post_state,
    })

def publish_sensors_async() -> None:
    return home_assistant.publish_sensors_async(dependencies={'publish_sensors': publish_sensors})


def json_response(handler: BaseHTTPRequestHandler, payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(data)))
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Referrer-Policy', 'no-referrer')
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)


def read_json(handler: BaseHTTPRequestHandler, max_bytes: int = 12 * 1024 * 1024) -> dict[str, Any]:
    try:
        length = int(handler.headers.get('Content-Length', '0') or 0)
        if length < 0 or length > max_bytes:
            raise ValueError('Upload is te groot.')
    except Exception:
        length = 0
    raw = handler.rfile.read(length) if length else b'{}'
    try:
        data = json.loads(raw.decode('utf-8'))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


LOGIN_HTML = f'''<!doctype html>
<html lang="nl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#14273a"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Rit & Tank"><link rel="manifest" href="manifest.webmanifest"><link rel="apple-touch-icon" href="huisplan-icon-180.png?v=3410"><link rel="icon" type="image/png" href="huisplan-icon-192.png?v=3410"><title>Inloggen · Rit & Tank</title>
<style>:root{{color-scheme:dark}}*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;background:radial-gradient(circle at top,#1c2d3e,#0c0f12 55%);color:#f2f5f7;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;display:grid;place-items:center;padding:calc(24px + env(safe-area-inset-top)) 20px calc(24px + env(safe-area-inset-bottom))}}main{{width:min(100%,420px);background:#151c20;border:1px solid #3a526a;border-radius:28px;padding:26px;box-shadow:0 24px 70px #0008}}.icon{{width:min(100%,260px);height:auto;border-radius:12px;display:block;margin:0 auto 18px}}h1{{margin:0;text-align:center;font-size:30px}}p{{color:#c3c8cc;text-align:center;line-height:1.45}}label{{font-size:12px;font-weight:800;color:#cfd3d7}}input{{width:100%;margin-top:7px;border:1px solid #3a4b50;background:#0d1215;color:white;border-radius:15px;padding:14px;font-size:17px}}button{{width:100%;margin-top:15px;border:0;border-radius:15px;background:linear-gradient(135deg,#0e78b8,#1f61a3);color:white;padding:14px;font-size:17px;font-weight:900}}#message{{min-height:20px;margin-top:12px;color:#ff9ba5;text-align:center;font-size:13px}}small{{display:block;color:#868c92;text-align:center;margin-top:18px}}

</style></head>
<body><main><img class="icon" src="huisplan-logo.jpg?v=3410" alt="Huisplan-logo"><h1>Rit & Tank</h1><p>Log in op je zelfstandige ritten-app.</p><form id="login"><label for="password">Wachtwoord</label><input id="password" type="password" autocomplete="current-password" required autofocus><button type="submit">Inloggen</button><div id="message" role="alert"></div></form><small>Versie {APP_VERSION} · beveiligde standalone-modus</small></main>
<script>document.getElementById('login').addEventListener('submit',async e=>{{e.preventDefault();let m=document.getElementById('message'),b=e.currentTarget.querySelector('button');m.textContent='';b.disabled=true;try{{let r=await fetch('api/auth/login',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{password:document.getElementById('password').value}})}}),d=await r.json();if(!r.ok)throw new Error(d.error||'Inloggen mislukt');location.replace('./')}}catch(err){{m.textContent=err.message}}finally{{b.disabled=false}}}});</script></body></html>'''.encode('utf-8')


SETUP_HTML = f'''<!doctype html><html lang="nl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#14273a"><title>Standalone instellen · Rit & Tank</title><style>:root{{color-scheme:dark}}body{{margin:0;min-height:100vh;background:#0c0f12;color:#f2f5f7;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;display:grid;place-items:center;padding:24px}}main{{max-width:520px;background:#171c21;border:1px solid #6f542f;border-radius:24px;padding:24px}}h1{{margin-top:0}}p,li{{color:#b7c1c7;line-height:1.5}}code{{color:#aec9e5}}</style></head><body><main><h1>Standalone-modus nog niet gereed</h1><p>Stel in de Home Assistant add-onconfiguratie het volgende in:</p><ol><li><code>standalone_enabled</code> = aan</li><li><code>standalone_password</code> = minimaal 12 tekens</li><li>Publiceer poort 8099 uitsluitend achter een HTTPS reverse proxy.</li></ol><p>Start Rit & Tank daarna opnieuw. Ingress blijft ondertussen beschikbaar.</p><small>Rit & Tank {APP_VERSION}</small></main></body></html>'''.encode('utf-8')


def pwa_manifest() -> bytes:
    return json.dumps({
        'id': './',
        'name': 'Rit & Tank',
        'short_name': 'Rit & Tank',
        'description': 'Rit-, kilometer- en tankregistratie met Home Assistant-koppeling.',
        'lang': 'nl-NL',
        'dir': 'ltr',
        'start_url': './',
        'scope': './',
        'display': 'standalone',
        'display_override': ['window-controls-overlay', 'standalone', 'minimal-ui'],
        'orientation': 'portrait-primary',
        'background_color': '#0c0f12',
        'theme_color': '#14273a',
        'categories': ['auto', 'productivity', 'finance'],
        'icons': [
            {'src': 'huisplan-icon-180.png?v=3410', 'sizes': '180x180', 'type': 'image/png'},
            {'src': 'huisplan-icon-192.png?v=3410', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any maskable'},
            {'src': 'huisplan-icon-512.png?v=3410', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any maskable'},
        ],
        'shortcuts': [
            {'name': 'Nieuwe rit', 'short_name': 'Rit', 'url': './?open=trip', 'icons': [{'src': 'huisplan-icon-192.png?v=3410', 'sizes': '192x192'}]},
            {'name': 'Tankbeurt', 'short_name': 'Tanken', 'url': './?open=fuel', 'icons': [{'src': 'huisplan-icon-192.png?v=3410', 'sizes': '192x192'}]},
        ],
    }, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


SERVICE_WORKER = f'''const CACHE = "rit-tank-shell-{APP_VERSION}";
const SHELL = ["./", "manifest.webmanifest", "huisplan-icon-180.png?v=3410", "huisplan-icon-192.png?v=3410", "huisplan-icon-512.png?v=3410", "captur-2014.png", "receipt-scanner.js?v={APP_VERSION}", "receipt-archive.js?v={APP_VERSION}", "oil-history.js?v={APP_VERSION}"];
self.addEventListener("install", event => {{
  event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting()));
}});
self.addEventListener("activate", event => {{
  event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(key => key.startsWith("rit-tank-shell-") && key !== CACHE).map(key => caches.delete(key)))).then(() => self.clients.claim()));
}});
self.addEventListener("fetch", event => {{
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname.includes("/api/") || url.pathname.endsWith("/health")) return;
  if (request.mode === "navigate") {{
    event.respondWith(fetch(request).then(response => {{
      if (response.ok) caches.open(CACHE).then(cache => cache.put("./", response.clone()));
      return response;
    }}).catch(() => caches.match("./")));
    return;
  }}
  if (url.pathname.endsWith("/receipt-scanner.js") || url.pathname.endsWith("/receipt-archive.js")) {{
    event.respondWith(fetch(request).then(response => {{
      if (response.ok) {{
        const copy = response.clone();
        event.waitUntil(caches.open(CACHE).then(cache => cache.put(request, copy)));
      }}
      return response;
    }}).catch(() => caches.match(request)));
    return;
  }}
  event.respondWith(caches.match(request).then(cached => cached || fetch(request).then(response => {{
    if (response.ok) caches.open(CACHE).then(cache => cache.put(request, response.clone()));
    return response;
  }})));
}});
self.addEventListener("push", event => {{
  let data = {{title: "Rit & Tank", body: "Open de app voor de laatste ritstatus."}};
  try {{ data = Object.assign(data, event.data.json()); }} catch (_) {{}}
  event.waitUntil(self.registration.showNotification(data.title, {{
    body: data.body,
    icon: "huisplan-icon-192.png?v=3410",
    badge: "huisplan-icon-192.png?v=3410",
    tag: data.tag || "rit-tank",
    data: {{url: data.url || "./"}},
  }}));
}});
self.addEventListener("notificationclick", event => {{
  event.notification.close();
  const target = new URL(event.notification.data?.url || "./", self.registration.scope).href;
  event.waitUntil(clients.matchAll({{type: "window", includeUncontrolled: true}}).then(items => {{
    for (const client of items) {{ if (client.url.startsWith(self.registration.scope) && "focus" in client) return client.focus(); }}
    return clients.openWindow ? clients.openWindow(target) : undefined;
  }}));
}});
'''.encode('utf-8')


_ICON_CACHE: dict[int, bytes] = {}


def app_icon_png(size: int) -> bytes:
    """Load the bundled Huisplan icon; keep legacy icon URLs compatible."""
    if size not in (180, 192, 512):
        raise ValueError('Unsupported icon size')
    if size not in _ICON_CACHE:
        _ICON_CACHE[size] = Path(__file__).with_name(f'huisplan-icon-{size}.png').read_bytes()
    return _ICON_CACHE[size]


APP_HTML = r'''<!doctype html>
<html lang="nl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="theme-color" content="#0d1115">
<meta name="application-name" content="Rit & Tank">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Rit & Tank">
<meta name="format-detection" content="telephone=no">
<meta name="color-scheme" content="dark">
<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" sizes="180x180" href="huisplan-icon-180.png?v=3410">
<link rel="icon" type="image/png" sizes="192x192" href="huisplan-icon-192.png?v=3410">
<title>Rit & Tank</title>
<style>

#pdfModal{z-index:90;align-items:stretch;background:#f4f5f5;padding-top:env(safe-area-inset-top)}#pdfModal .sheet{width:100%;max-width:100%;height:100%;max-height:100%;border:0;border-radius:0;padding:0;display:flex;flex-direction:column;overflow:hidden}.pdf-toolbar{flex-shrink:0;padding:10px 14px;background:#151f2a;color:white;border-bottom:1px solid #4f6b88}.pdf-toolbar .settings-actions{margin-top:8px;grid-template-columns:repeat(4,minmax(0,1fr))}.pdf-toolbar .linkbtn{font-size:14px;min-height:44px;padding:9px 6px}.pdf-toolbar h2{font-size:19px}.pdf-toolbar p{margin:8px 0 0;font-size:12px}#pdfPages{flex:1;min-height:0;overflow:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;background:#f4f5f5;padding:14px 8px calc(14px + env(safe-area-inset-bottom))}.pdf-page{max-width:850px;margin:0 auto 16px;background:white;box-shadow:0 2px 8px #0002}.pdf-page svg{display:block;width:100%;height:auto}body.pdf-preview-open{overflow:hidden}
@media(max-width:480px){.pdf-toolbar .settings-actions{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media print{@page{size:A4;margin:0}html,body{margin:0!important;padding:0!important;background:white!important;height:auto!important;overflow:visible!important}body.printing-pdf>*:not(#pdfModal){display:none!important}body.printing-pdf #pdfModal{display:block!important;position:static!important;padding:0!important;background:white!important}body.printing-pdf #pdfModal .sheet{display:block!important;overflow:visible!important;height:auto!important;max-height:none!important;padding:0!important;background:white!important}body.printing-pdf .pdf-toolbar{display:none!important}body.printing-pdf #pdfPages{overflow:visible!important;padding:0!important;display:block!important;background:white!important}body.printing-pdf .pdf-page{width:210mm;height:297mm;margin:0!important;max-width:none;box-shadow:none;break-after:page;page-break-after:always}body.printing-pdf .pdf-page:last-child{break-after:auto;page-break-after:auto}body.printing-pdf .pdf-page svg{width:210mm;height:297mm}}

#pdfPeriodModal label{display:block;margin-top:16px;color:var(--muted)}#pdfPeriodModal input,#pdfPeriodModal select{display:block;width:100%;margin-top:6px;padding:14px;border:1px solid #34404a;border-radius:14px;background:#0e1216;color:white;font-size:17px}#pdfPeriodModal p{line-height:1.5}
#pdfPeriodModal .sheet,#tripEditModal .sheet{box-sizing:border-box;overflow-x:hidden;min-width:0}#pdfPeriodModal h2{font-size:20px;overflow-wrap:anywhere}.report-issue{border:1px solid #34404a;border-left:3px solid var(--accent,#7fabd7);border-radius:12px;padding:12px;margin:12px 0;overflow-wrap:anywhere;min-width:0}.report-warning{border-left-color:#d9a441}.report-error{border-left-color:#cf7777}.report-ok{border-left-color:#7fabd7}.report-issue p{margin:8px 0}.report-issue button,#reportWarningModal button{min-height:44px;white-space:normal}.report-issue input{width:100%;max-width:100%;min-width:0;box-sizing:border-box}#reportExportButton{white-space:normal}#reportExportButton:disabled,#editTripSave:disabled{opacity:.5}#tripEditModal .sheet{max-height:100%;overflow-y:auto}#tripEditModal input[type="search"]{font-size:16px}#tripEditModal .edit-address-choices{max-height:34vh;max-height:34dvh;overflow-y:auto;overscroll-behavior:contain}#tripEditModal .edit-address-choices button{min-height:48px;text-align:left;white-space:normal;overflow-wrap:anywhere;touch-action:manipulation}
:root{--bg:#0c0f12;--card:#171c21;--card2:#10161b;--line:#2b3540;--text:#f4f7fa;--muted:#97a7b4;--blue:#52baff;--teal:#7fabd7;--orange:#ffb75d;--red:#ff6d7d;--gold:#ffc35f;--shadow:0 12px 34px rgba(0,0,0,.3)}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}body{min-height:100vh;padding:env(safe-area-inset-top) 0 env(safe-area-inset-bottom)}body.modal-open{position:fixed;width:100%;overflow:hidden}button,input,textarea,select{font:inherit}.app{max-width:900px;margin:auto;padding:13px 13px 42px}.topbar{display:flex;align-items:center;justify-content:space-between;padding:7px 3px 13px}.brand{display:flex;gap:10px;align-items:center}.brand-icon{font-size:29px}.brand h1{font-size:21px;margin:0}.brand small{color:var(--muted)}.iconbtn{width:46px;height:46px;border-radius:15px;background:var(--card);border:1px solid var(--line);color:var(--text);font-size:20px}.hero{background:linear-gradient(145deg,#14273a,#151f2a 58%,#171a1d);border:1px solid #355779;border-radius:25px;padding:19px;box-shadow:var(--shadow);display:grid;grid-template-columns:1fr auto;gap:12px}.hero .eyebrow{color:var(--teal);font-weight:900;text-transform:uppercase;font-size:11px;letter-spacing:.08em}.hero h2{font-size:29px;line-height:1.05;margin:4px 0}.odo{font-size:17px;color:#d9e3ea}.hero-stat{text-align:right;align-self:center}.hero-stat strong{font-size:31px;display:block}.hero-stat span{color:var(--muted);font-size:11px}.since-full{margin-top:5px;color:#d6dee5;font-size:11px}.quick{display:grid;grid-template-columns:1.3fr 1fr;gap:9px;margin:11px 0}.quick button{border:0;border-radius:18px;padding:17px 12px;color:white;font-weight:900;font-size:16px}.primary{background:linear-gradient(135deg,#0d78ba,#2061a3)}.secondary{background:#1b2229;border:1px solid var(--line)!important}.tabs{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;padding:5px;background:#12171b;border:1px solid var(--line);border-radius:17px;margin:13px 0}.tab{border:0;background:transparent;color:var(--muted);padding:11px 3px;border-radius:12px;font-weight:900}.tab.active{background:#25323c;color:white;box-shadow:inset 0 0 0 1px #344552}.period-title{display:flex;align-items:end;justify-content:space-between;margin:17px 2px 8px}.period-title h3{margin:0;font-size:21px}.period-title span{font-size:12px;color:var(--muted)}.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.kpi{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:13px;min-width:0}.kpi .ico{font-size:19px}.kpi b{display:block;font-size:21px;margin-top:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.kpi span{display:block;font-size:11px;color:var(--muted);margin-top:4px}.kpi.em{border-color:#39536d;background:#161e26}.fullavg{margin-top:10px;background:linear-gradient(135deg,#241d10,#1c1812);border:1px solid #725122;border-radius:18px;padding:14px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:12px}.fullavg b{font-size:25px;color:var(--gold)}.fullavg div:last-child{text-align:right;color:var(--muted);font-size:12px;margin-left:auto}.fullavg-kmpl{display:block;color:var(--gold);font-size:18px;font-weight:800;margin-top:4px;white-space:nowrap}.kpi .kpi-kmpl{display:block;font-size:15px;font-weight:800;color:var(--teal);margin-top:4px}.card{background:var(--card);border:1px solid var(--line);border-radius:20px;margin-top:12px;padding:15px}.cardhead{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}.cardhead h3{margin:0;font-size:18px}.seg{display:flex;background:#10161a;border-radius:10px;padding:3px;overflow:auto}.seg button{border:0;background:transparent;color:var(--muted);padding:6px 8px;border-radius:8px;font-size:11px;white-space:nowrap}.seg button.active{background:#29343e;color:white}.chart-scroll{overflow-x:auto;padding-bottom:5px}.chart{height:190px;display:flex;align-items:flex-end;gap:7px;min-width:100%;padding:15px 4px 0;border-bottom:1px solid #2c343c}.bar-wrap{flex:1;min-width:27px;height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center}.bar{width:min(28px,80%);min-height:2px;background:linear-gradient(180deg,#63c9ff,#1977bb);border-radius:8px 8px 2px 2px}.bar.orange{background:linear-gradient(180deg,#ffd27e,#d88920)}.bar-val{font-size:9px;color:#aab8c3;margin-bottom:4px;white-space:nowrap}.bar-label{font-size:10px;color:#8e9ba6;margin-top:7px}.station-list,.history{display:flex;flex-direction:column;gap:8px}.station-row{display:grid;grid-template-columns:43px 1fr auto;gap:10px;align-items:center;background:#10161b;border:1px solid #26313a;border-radius:15px;padding:11px}.station-icon{width:42px;height:42px;border-radius:13px;background:#19222c;display:flex;align-items:center;justify-content:center;font-size:21px}.station-row strong{display:block}.station-row small{display:block;color:var(--muted);margin-top:3px;line-height:1.25}.maplink{display:inline-flex;align-items:center;justify-content:center;text-decoration:none;color:#8dd2ff;background:#142635;border:1px solid #25455d;border-radius:11px;padding:8px 9px}.event{display:grid;grid-template-columns:45px 1fr auto;gap:10px;align-items:center;padding:11px;border-radius:14px;background:#10161b;border:1px solid #252e36}.event-icon{width:42px;height:42px;border-radius:13px;display:flex;align-items:center;justify-content:center;background:#1b2b34;font-size:20px}.event strong{display:block;font-size:14px}.event small{display:block;color:var(--muted);margin-top:3px;line-height:1.3}.event .right{text-align:right}.event .right b{display:block}.event-actions{display:flex;justify-content:flex-end;gap:4px;margin-top:3px}.trash{background:none;border:0;color:#84919d;font-size:17px;padding:4px}.empty{text-align:center;color:var(--muted);padding:25px 8px}.toast{position:fixed;pointer-events:none;left:50%;bottom:calc(25px + env(safe-area-inset-bottom));transform:translateX(-50%) translateY(120px);opacity:0;background:#f1f5f9;color:#112131;padding:11px 16px;border-radius:14px;font-weight:800;transition:.25s;z-index:80;box-shadow:var(--shadow);max-width:90vw;text-align:center}.toast.show{transform:translateX(-50%) translateY(0);opacity:1}.toast.error{background:#ffe2e5;color:#59131a}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:30;display:none;align-items:flex-end;justify-content:center;overflow:hidden;overscroll-behavior:contain}.modal.show{display:flex}.sheet{width:min(100%,640px);max-height:calc(100dvh - env(safe-area-inset-top) - env(safe-area-inset-bottom) - 12px);overflow-y:auto;overflow-x:hidden;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;touch-action:pan-y;background:#14191e;border:1px solid #303943;border-radius:27px 27px 0 0;padding:12px 16px calc(21px + env(safe-area-inset-bottom));box-shadow:0 -20px 55px rgba(0,0,0,.45)}.grab{width:44px;height:5px;border-radius:5px;background:#4a5259;margin:0 auto 13px}.sheethead{display:flex;align-items:center;justify-content:space-between}.sheethead h2{margin:0;font-size:22px}.close{background:#222a31;border:0;color:white;width:38px;height:38px;border-radius:12px}.field{margin-top:13px}.field label{display:block;color:#afbac3;font-size:12px;font-weight:800;margin:0 0 6px 3px}.field input,.field textarea,.field select{width:100%;border:1px solid #34404a;background:#0e1216;color:white;border-radius:14px;padding:13px;font-size:17px;outline:none}.field input:focus,.field textarea:focus,.field select:focus{border-color:#4faee8}.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.wheel-title{text-align:center;color:#aeb9c2;font-size:12px;font-weight:900;margin-top:14px}.wheelbox{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:4px;margin-top:5px}.wheelbox.liters{grid-template-columns:minmax(0,1.2fr) auto minmax(0,1fr) minmax(0,1fr)}.wheelbox.liters .wheel{min-width:0}#receiptScanStatus:empty{display:none}.wheelbox.price{grid-template-columns:.8fr auto .7fr .7fr .7fr}.wheel-sep{font-size:30px;color:#71808d}.wheel{height:150px;overflow-y:auto;scroll-snap-type:y mandatory;border-radius:16px;background:#0d1115;border:1px solid #303a43;position:relative;scrollbar-width:none;padding:50px 0}.wheel::-webkit-scrollbar{display:none}.wheel:after{content:"";position:absolute;left:5px;right:5px;top:50px;height:50px;border-top:1px solid #4b5965;border-bottom:1px solid #4b5965;pointer-events:none}.wheel-item{height:50px;scroll-snap-align:center;display:flex;align-items:center;justify-content:center;font-size:22px;color:#7f8d99;transition:.15s}.wheel-item.sel{font-size:29px;font-weight:900;color:white}.live-total{text-align:center;font-size:15px;color:#b7c4cd;margin-top:9px}.live-total b{color:var(--teal);font-size:21px}.station-input{display:grid;grid-template-columns:1fr 54px;gap:8px}.locate{border:1px solid #2f6685;background:#132938;color:#80cfff;border-radius:14px;font-size:23px}.location-status{font-size:11px;color:var(--muted);margin:7px 3px 0}.location-status.ok{color:#98b7d6}.location-status.err{color:#ff9aa4}.station-results{display:flex;flex-direction:column;gap:7px;margin-top:8px}.station-choice{width:100%;text-align:left;background:#10171c;border:1px solid #2d3943;border-radius:14px;padding:11px;color:white}.station-choice b{display:block;font-size:14px}.station-choice small{display:block;color:#9caab5;margin-top:3px;line-height:1.25}.google-attrib{text-align:right;color:#83929e;font-size:10px;margin:7px 4px 0}.google-attrib b{color:#dfe5ea;letter-spacing:.02em}.toggle{display:flex;align-items:center;justify-content:space-between;background:#0f1418;border:1px solid #303943;padding:12px 13px;border-radius:14px;margin-top:13px}.switch{position:relative;width:50px;height:29px}.switch input{display:none}.slider{position:absolute;inset:0;background:#343c44;border-radius:20px}.slider:before{content:"";position:absolute;width:23px;height:23px;left:3px;top:3px;background:white;border-radius:50%;transition:.2s}.switch input:checked + .slider{background:#2d6aa7}.switch input:checked + .slider:before{transform:translateX(21px)}.save{width:100%;margin-top:15px;border:0;border-radius:16px;background:linear-gradient(135deg,#0e78b8,#1f61a3);color:white;padding:15px;font-size:17px;font-weight:900}.settings-actions{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;margin-top:14px}.linkbtn{display:block;text-align:center;text-decoration:none;color:white;background:#20272e;border:1px solid #34404a;padding:12px;border-radius:14px;font-weight:800}.tech{background:#10161a;border:1px solid #2a343d;border-radius:14px;padding:11px;margin-top:14px;color:#a7b5bf;font-size:12px;line-height:1.45}.badge-ok{color:#8aafd3}.badge-off{color:#ffbe72}
.view-tabs{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:12px 0;background:#10161b;border:1px solid var(--line);padding:5px;border-radius:17px}.view-tab{border:0;border-radius:12px;background:transparent;color:var(--muted);font-weight:900;padding:11px}.view-tab.active{background:#24323d;color:white}.view{display:none}.view.active{display:block}.business-launch{width:100%;margin-top:-2px;margin-bottom:11px;border:1px solid #5a4729;background:linear-gradient(135deg,#342715,#241d12);color:#ffd38a;border-radius:18px;padding:15px;font-weight:900;font-size:16px}.biz-hero{background:linear-gradient(145deg,#251b0f,#1b1712 60%,#11171a);border:1px solid #6d4f27;border-radius:22px;padding:16px;margin-top:11px}.biz-hero.active-trip{border-color:#3b658e;background:linear-gradient(145deg,#142331,#171f27 65%,#11171a)}.biz-hero h3{margin:3px 0 7px;font-size:21px}.biz-hero p{margin:4px 0;color:var(--muted);font-size:13px;line-height:1.35}.biz-actions{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px}.biz-actions button{border:0;border-radius:14px;padding:13px 9px;font-weight:900;color:white}.biz-next{background:#176d91}.biz-finish{background:#996b21}.biz-start{background:linear-gradient(135deg,#1d4c7c,#1274a6);width:100%;border:0;border-radius:15px;padding:14px;color:white;font-weight:900;margin-top:12px}.biz-kpis{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:10px}.trip-card{background:#10161b;border:1px solid #2a343c;border-radius:16px;padding:12px;margin-bottom:9px}.trip-top{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}.trip-top strong{font-size:14px}.trip-top small{color:var(--muted)}.trip-km{font-weight:900;color:var(--teal);white-space:nowrap}.trip-route{margin-top:9px;display:flex;flex-direction:column;gap:6px}.trip-stop{display:grid;grid-template-columns:20px 1fr auto;gap:7px;align-items:start;font-size:12px}.trip-stop .dot{color:#62c9ff}.trip-stop small{display:block;color:var(--muted);margin-top:2px}.trip-stop a{text-decoration:none}.trip-actions{display:flex;justify-content:flex-end;margin-top:8px}.trip-location-box{background:#0e1519;border:1px solid #2d3a43;border-radius:14px;padding:12px;margin-top:12px}.trip-location-box b{display:block}.trip-location-box small{display:block;color:var(--muted);margin-top:4px;line-height:1.3}.location-big{width:100%;border:1px solid #2e6d8e;background:#132b3a;color:#84d2ff;border-radius:15px;padding:14px;font-weight:900;margin-top:8px}.trip-location-actions{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px;margin-top:8px}.trip-location-actions .location-big{min-width:0;min-height:52px;margin-top:0;padding:12px 7px;font-size:14px;line-height:1.2;white-space:normal;overflow-wrap:normal;word-break:normal}.trip-location-actions .location-current{grid-column:1/-1}.purpose-grid{display:grid;grid-template-columns:1fr 1fr;gap:9px}
@media(max-width:560px){.app{padding:10px 10px 34px}.hero{padding:17px;border-radius:22px;grid-template-columns:1fr}.hero h2{font-size:25px}.hero-stat{text-align:left;display:flex;align-items:end;gap:8px}.hero-stat strong{font-size:27px}.hero-stat span{padding-bottom:3px}.kpis{grid-template-columns:repeat(2,1fr)}.kpi b{font-size:20px}.chart{min-width:520px}.quick button{font-size:15px;padding:16px 10px}.event{grid-template-columns:42px 1fr auto}.row2{grid-template-columns:1fr}.fullavg{align-items:center}.fullavg b{font-size:23px}.station-row{grid-template-columns:42px 1fr auto}.cardhead{align-items:flex-start;flex-direction:column}.seg{width:100%;justify-content:space-between}.seg button{flex:1}.sheet{padding-left:13px;padding-right:13px}}

/* V3.1 guided input */
.guide-section{margin-top:12px;padding:12px;border:1px solid #27323b;border-radius:18px;background:#10151a;scroll-margin:14px;transition:border-color .2s,background .2s,box-shadow .2s}
.guide-section.active{border-color:#2d7aa3;background:#111d24;box-shadow:0 0 0 2px rgba(82,186,255,.08)}
.guide-head{display:flex;align-items:center;gap:8px;margin-bottom:8px}.guide-head b{font-size:14px}.guide-head small{margin-left:auto;color:var(--muted);font-size:10px;text-align:right}
.step-badge{width:25px;height:25px;border-radius:9px;background:#17354a;color:#7fd0ff;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:12px;flex:0 0 auto}
.guide-next{width:100%;margin-top:9px;border:1px solid #2d5368;background:#132632;color:#9cdcff;border-radius:13px;padding:11px;font-weight:900}
.odo-wheelbox{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:4px;align-items:center}.odo-wheelbox .wheel{height:140px;padding:45px 0;border-radius:14px}.odo-wheelbox .wheel:after{top:45px}.odo-wheelbox .wheel-item{font-size:20px}.odo-wheelbox .wheel-item.sel{font-size:28px}.odo-live{text-align:center;margin-top:8px}.odo-live b{font-size:28px;color:#fff}.odo-live span{color:var(--muted);margin-left:5px}.odo-last{text-align:center;color:#81909c;font-size:10px;margin-top:4px}.guide-date input{font-size:16px}.guide-tip{font-size:10px;color:#8fa0ac;line-height:1.35;margin-top:7px;text-align:center}
@media(max-width:420px){.guide-section{padding:10px}.odo-wheelbox{gap:3px}.odo-wheelbox .wheel-item{font-size:18px}.odo-wheelbox .wheel-item.sel{font-size:25px}}

[hidden]{display:none!important}.scan-card{display:flex;flex-direction:column;align-items:center;gap:8px;padding:20px;background:#1f2d3a;border:1px solid #4f6b88;border-radius:18px;cursor:pointer;text-align:center}.scan-card>span{font-size:52px}.scan-card>b{font-size:20px}.scan-card small{color:var(--muted)}.address-choices .selected{outline:2px solid #89afd5}.address-choices{display:grid;gap:6px;margin-top:12px}#receiptScanStatus{font-size:13px;line-height:1.5}#pdfModal .linkbtn{font:inherit} .export-actions{display:flex;gap:8px;align-items:center}.pdf-link{background:#1b2127;border-color:#3a5774;color:#a2c0de}.export-actions .maplink{min-width:42px;text-align:center}.trip-type-pill{display:inline-flex;padding:4px 8px;border-radius:999px;font-size:10px;font-weight:900;margin-top:4px}.trip-type-pill.business{background:#172839;color:#92b7db}.trip-type-pill.private{background:#3b2028;color:#ff9bad}.trip-type-pill.mixed{background:#3b2f15;color:#ffd27a}.trip-actions{gap:7px}.editbtn{background:#172635;border:1px solid #2d5069;color:#8dd2ff;border-radius:10px;padding:6px 9px}.audit-list{display:flex;flex-direction:column;gap:7px}.audit-row{background:#10161b;border:1px solid #27323b;border-radius:13px;padding:10px}.audit-row b{font-size:12px}.audit-row small{display:block;color:var(--muted);font-size:10px;margin-top:3px}.tax-note{font-size:11px;line-height:1.35;color:#a8b5bf;background:#13191e;border:1px solid #2b3540;border-radius:13px;padding:10px;margin-top:9px}.receipt-link{display:inline-flex;align-items:center;justify-content:center;text-decoration:none;background:#2a2117;border:1px solid #624821;color:#ffd28b;border-radius:11px;padding:8px 9px}.filepick{display:block;background:#0f1418;border:1px dashed #3b4a55;border-radius:14px;padding:12px}.filepick input{padding:0;border:0;background:transparent;font-size:13px}.fiscal-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}

.smart-place-bar{display:flex;gap:8px;margin-top:10px}.smart-place-bar button{flex:1;border:1px solid #385064;background:#13212c;color:#9dd9ff;border-radius:14px;padding:11px;font-weight:900}.known-list{display:flex;flex-direction:column;gap:8px}.known-row{display:grid;grid-template-columns:42px 1fr auto;gap:10px;align-items:center;background:#10171c;border:1px solid #2b3841;border-radius:15px;padding:10px}.known-icon{font-size:24px;text-align:center}.known-row small{display:block;color:var(--muted);margin-top:2px;line-height:1.3}.known-row .known-address{color:#edf0f3;font-size:12px}.known-actions{display:flex;gap:5px}.known-actions button{border:0;border-radius:10px;padding:7px 9px;background:#1c2b36;color:#a8dbff}.suggest-box{display:none;margin:12px 0;background:linear-gradient(145deg,#17222c,#112027);border:1px solid #3c5f83;border-radius:16px;padding:12px}.suggest-box.show{display:block}.suggest-box b{font-size:14px}.suggest-box small{display:block;color:#9db0ba;margin-top:4px;line-height:1.35}.segment-choice{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:9px}.segment-choice button{border:1px solid #35434c;background:#11181d;color:#aab8c2;border-radius:13px;padding:12px;font-weight:900}.segment-choice button.active.business{background:#172839;border-color:#345e88;color:#9cbfe2}.segment-choice button.active.private{background:#3b2028;border-color:#a1465e;color:#ff9bad}.segment-badge{display:inline-flex;margin-left:6px;padding:3px 7px;border-radius:999px;font-size:9px;font-weight:900;background:#1a2a34;color:#8fd5ff}.leg-pill{display:inline-flex;padding:2px 7px;border-radius:999px;font-size:9px;font-weight:900;margin-left:5px}.leg-pill.business{background:#172839;color:#92b7db}.leg-pill.private{background:#3b2028;color:#ff9bad}.place-radius{display:flex;align-items:center;gap:10px}.place-radius input{flex:1}.place-preview{padding:10px;background:#0f1519;border:1px solid #2a3740;border-radius:13px;color:#9fc2d9;font-size:12px;margin-top:8px}
.assistant-panel{display:none;margin:10px 0;border:1px solid #3c5f83;background:linear-gradient(145deg,#131e2a,#111c24);border-radius:18px;padding:13px}.assistant-panel.show{display:block}.assistant-head{display:flex;justify-content:space-between;gap:10px;align-items:flex-start}.assistant-head b{font-size:15px}.assistant-head small{display:block;color:#9fb1bc;margin-top:3px;line-height:1.35}.assistant-status{font-size:10px;padding:5px 8px;border-radius:999px;background:#1d2a37;color:#a1bfde;font-weight:900;white-space:nowrap}.assistant-status.off{background:#33251a;color:#ffc17a}.assistant-list{display:flex;flex-direction:column;gap:8px;margin-top:10px}.assistant-item{position:relative;min-width:0;background:#0d161b;border:1px solid #2b4246;border-radius:14px;padding:10px 52px 10px 10px}.assistant-route{font-weight:900;font-size:13px;overflow-wrap:anywhere}.assistant-meta{font-size:10px;color:#94a6b2;margin-top:3px;line-height:1.35;overflow-wrap:anywhere}.assistant-actions{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin-top:8px}.assistant-actions button{min-width:0;border:1px solid #34454f;background:#152029;color:#c5d2da;border-radius:10px;padding:9px 7px;font-weight:900;white-space:normal}.assistant-actions .private{background:#342028;border-color:#864052;color:#ff9bad}.assistant-actions .business{background:#172838;border-color:#345678;color:#9dbddc}.assistant-actions .complete{background:#12304a;border-color:#28638e;color:#8fd1ff}.assistant-actions .edit-address{background:#2e2711;border-color:#8e6f28;color:#ffd479}.assistant-dismiss{position:absolute;right:10px;top:10px;width:36px;height:36px;min-width:36px;border-radius:50%;border:1px solid #52626b;background:#152029;color:#fff;font-size:22px;line-height:1}.assistant-zone-ok{color:#94b5d7}.assistant-zone-err{color:#ff9a9a}.assistant-settings{margin-top:14px;padding:12px;background:#0f1519;border:1px solid #2d3a43;border-radius:15px}.assistant-settings h3{margin:0 0 6px;font-size:15px}.assistant-settings p{margin:0 0 9px;color:#91a2ae;font-size:11px;line-height:1.4}.assistant-route-big{font-size:18px;font-weight:900;text-align:center;padding:11px;background:#0e151a;border:1px solid #2c3942;border-radius:14px;margin-top:10px}.assistant-note{font-size:11px;color:#9fb0ba;line-height:1.4;margin-top:8px}.odo-suggest{display:none;margin:2px 0 10px;padding:18px;border:1px solid rgba(114,170,226,.38);background:linear-gradient(145deg,#17293b,#0f1822);border-radius:21px;text-align:center;box-shadow:0 14px 35px rgba(0,0,0,.22)}.odo-suggest.show{display:block}.odo-suggest-label{color:#a0c2e4;font-size:10px;font-weight:900;letter-spacing:.14em;text-transform:uppercase}.odo-suggest-value{font-size:42px;font-weight:900;letter-spacing:-.055em;margin-top:7px;color:#fff}.odo-suggest-value span{font-size:16px;letter-spacing:0;color:#d1d6dc}.odo-suggest-detail{color:#b3bac2;font-size:11px;line-height:1.4;margin-top:8px}.odo-suggest-actions{display:grid;grid-template-columns:1.35fr .65fr;gap:8px;margin-top:15px}.odo-suggest-accept,.odo-suggest-edit{border-radius:15px;padding:13px 8px;font-weight:900}.odo-suggest-accept{border:0;background:linear-gradient(135deg,#7bafe2,#2f73b8);color:#091725}.odo-suggest-edit{border:1px solid rgba(172,194,215,.23);background:#141b22;color:#f3f5f7}.odo-editor[hidden]{display:none}
.offline-banner{display:none;position:sticky;top:calc(env(safe-area-inset-top) + 4px);z-index:25;margin:0 auto 10px;max-width:620px;padding:9px 12px;border-radius:13px;background:#3a2917;border:1px solid #80602f;color:#ffd491;text-align:center;font-size:12px;font-weight:800}.offline-banner.show{display:block}.pwa-card{margin-top:14px;padding:13px;border-radius:17px;background:linear-gradient(145deg,#15202b,#111c22);border:1px solid #385572}.pwa-card b{display:block}.pwa-card small{display:block;color:#bcc2c8;line-height:1.4;margin:4px 0 10px}.pwa-install{width:100%;border:1px solid #436689;background:#192a3c;color:#a9c7e4;border-radius:13px;padding:12px;font-weight:900}.pwa-install:disabled{opacity:.6}

/* V4.2 premium mobile interface */
:root{--bg:#090d11;--card:#10151b;--card2:#0c1015;--line:rgba(158,189,220,.16);--text:#f2f5f8;--muted:#a1a9b1;--blue:#699ccf;--teal:#72aae2;--orange:#ffc66e;--red:#ff778a;--gold:#ffc66e;--shadow:0 22px 60px rgba(0,0,0,.34)}
html{background:#06090b}body{background:radial-gradient(circle at 50% -12%,rgba(48,93,138,.19),transparent 34%),linear-gradient(180deg,#0a0e12 0%,#090d11 55%,#06090b 100%);background-attachment:fixed}.app{max-width:680px;padding:10px 16px calc(112px + env(safe-area-inset-bottom))}.topbar{padding:9px 2px 17px}.brand{gap:12px}.brand-mark{width:48px;height:48px;border-radius:17px;display:grid;place-items:center;color:var(--teal);background:linear-gradient(145deg,rgba(86,152,219,.16),rgba(26,58,89,.12));border:1px solid rgba(114,170,226,.25);box-shadow:inset 0 1px 0 rgba(255,255,255,.07)}.brand-mark svg{width:29px;height:29px}.brand h1{font-size:25px;letter-spacing:-.035em}.brand small{font-size:13px;margin-top:2px;display:block}.iconbtn{width:48px;height:48px;border-radius:50%;display:grid;place-items:center;background:rgba(17,25,32,.82);border:1px solid rgba(163,186,210,.2);color:#f0f5fa;box-shadow:inset 0 1px 0 rgba(255,255,255,.05)}.iconbtn svg{width:21px;height:21px}
.hero{position:relative;overflow:hidden;min-height:224px;padding:24px;border:1px solid rgba(114,170,226,.34);border-radius:28px;background:radial-gradient(circle at 82% 26%,rgba(99,148,197,.18),transparent 30%),linear-gradient(145deg,#162738,#0f1a25 58%,#0b1117);box-shadow:0 24px 70px rgba(0,0,0,.38),inset 0 1px 0 rgba(255,255,255,.05);grid-template-columns:minmax(0,1.25fr) minmax(130px,.75fr);align-items:center}.hero:after{content:"";position:absolute;inset:auto -18% -55% 22%;height:180px;border-radius:50%;border-top:1px solid rgba(155,195,236,.2);transform:rotate(-8deg);box-shadow:0 -25px 70px rgba(43,107,170,.08);pointer-events:none}.hero-copy{position:relative;z-index:2}.hero .eyebrow{color:#93bde8;font-size:10px;letter-spacing:.16em}.hero h2{font-size:20px;font-weight:650;color:#d5dadf;margin:8px 0 16px}.odo{display:flex;align-items:baseline;gap:7px;color:white}.odo strong{font-size:43px;line-height:1;font-weight:850;letter-spacing:-.055em}.odo span{font-size:18px;font-weight:750;color:#f3f5f7}.hero-consumption{display:flex;align-items:center;gap:8px;margin-top:18px;color:#f3f5f7;font-size:13px}.hero-consumption svg{width:18px;height:18px;color:var(--teal)}.hero-consumption strong{font-size:16px}.since-full{margin-top:8px;color:#a4adb7;font-size:11px}.hero-car{position:relative;z-index:1;color:rgba(155,195,236,.88);align-self:center}.hero-car svg{width:100%;height:auto;filter:drop-shadow(0 14px 16px rgba(0,0,0,.45))}.hero-car .car-body{fill:rgba(10,18,25,.74);stroke:currentColor;stroke-width:3}.hero-car .car-glass{fill:rgba(117,162,208,.13);stroke:rgba(190,216,243,.42);stroke-width:2}.hero-car .wheel{fill:#090d11;stroke:#86b2df;stroke-width:3}
.dashboard-actions{margin:15px 0 13px}.trip-primary{width:100%;min-height:66px;border:1px solid rgba(172,206,239,.52);border-radius:22px;color:#091724;background:linear-gradient(135deg,#82b4e6 0%,#4488cb 50%,#2d6dae 100%);box-shadow:0 17px 38px rgba(46,123,199,.2),inset 0 1px 0 rgba(255,255,255,.52);font-size:18px;font-weight:900;display:flex;align-items:center;justify-content:center;gap:11px}.trip-primary svg{width:23px;height:23px}.action-row{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px}.action-secondary{min-height:64px;border:1px solid rgba(163,186,208,.2);border-radius:20px;background:linear-gradient(145deg,rgba(23,32,40,.96),rgba(11,17,23,.96));color:#f2f5f8;font-weight:800;display:flex;align-items:center;justify-content:center;gap:10px;box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}.action-secondary svg{width:21px;height:21px;color:var(--teal)}
.tabs{margin:15px 0;padding:4px;border-radius:17px;background:rgba(7,10,14,.7);border-color:rgba(168,192,215,.15)}.tab{padding:10px 3px;font-size:12px}.tab.active{background:linear-gradient(145deg,#1d2936,#141e28);box-shadow:inset 0 0 0 1px rgba(130,178,226,.23),0 7px 16px rgba(0,0,0,.2)}.period-title{margin:22px 3px 11px}.period-title h3{font-size:24px;letter-spacing:-.035em}.kpis{gap:10px}.kpi{background:linear-gradient(145deg,rgba(21,29,37,.95),rgba(10,15,21,.96));border-color:rgba(163,189,214,.15);border-radius:20px;padding:15px;box-shadow:inset 0 1px 0 rgba(255,255,255,.025)}.kpi.em{background:linear-gradient(145deg,#162432,#0f1822);border-color:rgba(114,170,226,.28)}.kpi b{font-size:22px;letter-spacing:-.035em}.kpi span{color:#9aa3ad}.fullavg{border-radius:20px;background:linear-gradient(135deg,rgba(69,45,13,.72),rgba(27,24,15,.94));border-color:rgba(255,190,88,.28)}.card{border-radius:23px;background:linear-gradient(145deg,rgba(18,25,32,.96),rgba(9,13,17,.97));border-color:rgba(161,187,213,.14);box-shadow:inset 0 1px 0 rgba(255,255,255,.025)}.cardhead h3{font-size:19px}.bar{background:linear-gradient(180deg,#81b3e5,#276098);box-shadow:0 0 14px rgba(86,148,210,.18)}.seg{background:#090e12}.seg button.active{background:#1d2a37;color:#eef5fc}.station-row,.event,.trip-card,.audit-row,.known-row,.assistant-item{background:rgba(7,12,16,.74);border-color:rgba(157,181,206,.14)}
.bottom-nav{position:fixed;z-index:24;left:50%;bottom:0;transform:translateX(-50%);width:min(680px,100%);display:grid;grid-template-columns:repeat(5,minmax(0,1fr));padding:9px 12px calc(8px + env(safe-area-inset-bottom));background:linear-gradient(180deg,rgba(10,15,20,.92),rgba(5,8,10,.98));border-top:1px solid rgba(158,186,213,.16);backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);box-shadow:0 -18px 45px rgba(0,0,0,.34)}.nav-item{position:relative;border:0;background:transparent;color:#919aa3;min-width:0;min-height:58px;border-radius:17px;padding:7px 4px 5px;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;font-size:11px;font-weight:750}.nav-item svg{width:23px;height:23px}.nav-item.active{color:var(--teal);background:rgba(87,148,209,.08)}.nav-item.active:after{content:"";position:absolute;bottom:2px;width:22px;height:3px;border-radius:4px;background:var(--teal);box-shadow:0 0 12px rgba(114,170,226,.5)}
.modal{background:rgba(2,5,8,.76);backdrop-filter:blur(7px);-webkit-backdrop-filter:blur(7px)}.sheet{background:linear-gradient(180deg,#13181d,#0a0e12);border-color:rgba(168,194,220,.18);border-radius:31px 31px 0 0;box-shadow:0 -30px 80px rgba(0,0,0,.55)}.grab{background:#4b5560}.close{border-radius:50%;background:#1b2229;border:1px solid rgba(165,189,213,.14)}.field label{color:#c3cad1}.field input,.field textarea,.field select{background:#090d11;border-color:rgba(167,188,209,.22);border-radius:16px}.field input:focus,.field textarea:focus,.field select:focus{border-color:#699ccf;box-shadow:0 0 0 3px rgba(105,156,207,.1)}.guide-section{background:rgba(9,14,18,.8);border-color:rgba(150,174,199,.15);border-radius:20px}.guide-section.active{background:linear-gradient(145deg,#121e2a,#0d151e);border-color:rgba(114,170,226,.34);box-shadow:0 0 0 3px rgba(114,170,226,.05)}.step-badge{background:#1c2d3d;color:#90bce7;border-radius:50%}.guide-next,.location-big{background:#15222e;border-color:#335270;color:#abcaea}.save,.biz-start{background:linear-gradient(135deg,#7bafe2,#2d72b8);color:#091725;box-shadow:0 14px 30px rgba(51,126,202,.16)}.toggle{background:#0a0f14;border-color:rgba(164,186,209,.18);border-radius:17px}.slider,.switch input:checked + .slider{transition:.2s}.switch input:checked + .slider{background:#367abe}
.toast{bottom:calc(94px + env(safe-area-inset-bottom));background:#eff5fb;color:#0e1b28}.biz-hero{border-radius:26px;background:linear-gradient(145deg,#231a0d,#121518);border-color:rgba(255,190,91,.28)}.biz-hero.active-trip{background:linear-gradient(145deg,#142435,#0e1822);border-color:rgba(114,170,226,.34)}
@media(max-width:560px){.app{padding:8px 13px calc(108px + env(safe-area-inset-bottom))}.hero{padding:21px;min-height:215px;grid-template-columns:minmax(0,1.35fr) minmax(110px,.65fr)}.hero h2{font-size:18px}.odo strong{font-size:38px}.hero-stat{display:block}.kpis{grid-template-columns:repeat(3,1fr)}.kpi{padding:13px 11px}.kpi .ico{font-size:16px}.kpi b{font-size:18px}.kpi span{font-size:10px}.chart{min-width:500px}.sheet{padding-left:15px;padding-right:15px}}
@media(max-width:390px){.hero{grid-template-columns:1fr 105px;padding:18px}.odo strong{font-size:34px}.action-secondary{font-size:13px}.kpis{grid-template-columns:repeat(2,1fr)}.brand h1{font-size:23px}}
.hero-car img{display:block;width:100%;height:auto;object-fit:contain;border-radius:20px}.hero-car{min-width:0}.hero{grid-template-columns:minmax(0,1fr) minmax(200px,1.1fr);gap:18px}
@media(max-width:560px){.hero{grid-template-columns:minmax(0,1fr);gap:12px}.hero-car{width:100%;max-width:360px;justify-self:center}.hero-car img{border-radius:16px}}
.physical-card{padding:16px;margin:12px 0;border:1px solid var(--line);border-radius:18px;background:var(--card);overflow-wrap:anywhere}
.physical-facts{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px;margin:12px 0}
.physical-facts small{display:block;color:var(--muted);font-size:12px}.physical-facts b{display:block;margin-top:5px;font-size:19px}
.physical-card input[type=text]{box-sizing:border-box;width:100%;min-width:0;font-size:22px;padding:14px;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:12px}
.physical-consent{display:flex;gap:10px;align-items:flex-start;font-size:14px;line-height:1.5;margin:14px 0}.physical-consent input{flex:0 0 auto;width:20px;height:20px}
.physical-warning{color:#ffcf81;white-space:pre-line;line-height:1.5;font-size:14px}
#distanceModal{z-index:1500}#distanceModal .sheet,#tripModal .sheet,#assistantModal .sheet{box-sizing:border-box;width:min(100%,620px);max-height:100%;overflow-y:auto;overflow-x:hidden;overscroll-behavior:contain;padding-bottom:calc(24px + env(safe-area-inset-bottom))}
#tripStepOdo{display:none}#distanceModal .physical-actions{display:grid;gap:10px;margin-top:16px}#distanceModal button{min-height:48px;white-space:normal}
@media(max-width:360px){.physical-facts{grid-template-columns:minmax(0,1fr)}}
/* Release 33.00: calm, touch-first physical odometer flow */
.trip-sheet{width:min(100%,680px)!important}
.simplified-odo-card{padding:clamp(18px,4vw,28px);border-radius:26px;background:linear-gradient(155deg,#13171b,#10161a 70%);border-color:rgba(127,171,215,.25)}
.physical-kicker{color:var(--teal);font-size:12px;font-weight:900;letter-spacing:.12em;text-transform:uppercase}
.simplified-odo-card h3{margin:6px 0 14px;font-size:clamp(24px,6vw,34px)}
.physical-startline{display:flex;align-items:baseline;justify-content:space-between;gap:16px;padding:12px 14px;margin:0 0 16px;border-radius:16px;background:#0b1113;border:1px solid rgba(255,255,255,.06)}
.physical-startline span{color:var(--muted);font-size:13px}.physical-startline b{font-size:clamp(22px,6vw,32px);color:#fff;white-space:nowrap}
.physical-input-label{display:block;color:var(--muted);font-size:13px;font-weight:800;margin-bottom:7px}
.physical-input-wrap{position:relative;min-width:0}
.simplified-odo-card #physicalTripValue{width:100%;min-width:0;height:clamp(94px,18vw,122px);padding:12px 72px 12px 14px;border-radius:22px;border:2px solid rgba(127,171,215,.32);background:#090e10;color:#fff;text-align:center;font-size:clamp(46px,13vw,76px);font-weight:900;line-height:1;letter-spacing:-.035em;font-variant-numeric:tabular-nums;outline:none}
.simplified-odo-card #physicalTripValue:focus{border-color:var(--teal);box-shadow:0 0 0 4px rgba(127,171,215,.10)}
.physical-input-unit{position:absolute;right:20px;top:50%;transform:translateY(-50%);color:var(--muted);font-weight:900;font-size:18px;pointer-events:none}
.physical-help{margin:12px 2px 4px;color:var(--muted);font-size:14px;line-height:1.45}
.physical-distance{margin:12px 0 0;color:#fff;font-weight:800;font-size:16px;min-height:24px}
.physical-distance strong{display:block;color:var(--teal);font-size:clamp(30px,9vw,46px);line-height:1.05;margin-top:4px}
.physical-primary,.trip-save-sticky{width:100%;min-height:60px;border:0;border-radius:18px;padding:14px 16px;font-size:17px;font-weight:950;line-height:1.2;touch-action:manipulation}
.physical-primary{margin-top:18px;background:linear-gradient(135deg,#90bbe6,#4c88c5);color:#091725;box-shadow:0 12px 28px rgba(76,136,197,.16);position:sticky;bottom:calc(8px + env(safe-area-inset-bottom));z-index:4}
#physicalTripCard:focus-within .physical-primary{position:static}.physical-primary.confirmed{background:#1f3041;color:#d2e4f5;border:1px solid #3c5f83;box-shadow:none}
.trip-save-sticky{margin-top:18px;margin-bottom:8px;background:linear-gradient(135deg,#90bbe6,#4c88c5);color:#091725;position:static;box-shadow:0 10px 26px rgba(0,0,0,.32)}
.gps-details{margin-top:18px;border-top:1px solid rgba(255,255,255,.08);padding-top:12px}.gps-details summary{cursor:pointer;color:#b6c4d2;font-weight:850;min-height:44px;display:flex;align-items:center;touch-action:manipulation}.gps-details .physical-facts{margin:8px 0}.gps-details .physical-warning{margin-bottom:0}
#tripStepLocation{padding:16px;border-radius:22px;border-color:rgba(127,171,215,.18);background:#0f1718}
#tripStepLocation .trip-location-box{padding:14px;border-radius:18px;background:#0b1214}
#tripStepLocation .location-big{min-height:58px;border-radius:17px;font-size:16px}
#tripStepLocation input{font-size:16px;min-height:50px}
#tripModal,#fuelModal,#receiptArchiveModal{--trip-safe-top:env(safe-area-inset-top);--trip-safe-bottom:env(safe-area-inset-bottom)}#tripModal .sheet,#fuelModal .sheet,#receiptArchiveModal .sheet{max-height:calc(100dvh - var(--trip-safe-top) - 12px);padding-bottom:calc(18px + var(--trip-safe-bottom));scroll-padding-bottom:calc(24px + var(--trip-safe-bottom))}/* Limit the trip sheet to the visualViewport-backed modal, not the full iOS layout viewport. */
#tripModal .sheet{max-height:min(calc(100% - var(--trip-safe-top) - 12px),calc(100dvh - var(--trip-safe-top) - 12px))}
#tripModal .sheethead,#fuelModal .sheethead,#receiptArchiveModal .sheethead{position:sticky;top:0;z-index:30;gap:12px;min-width:0;background:#14191e;padding-top:4px;padding-bottom:8px;padding-left:env(safe-area-inset-left);padding-right:env(safe-area-inset-right)}#tripModal .sheethead h2,#fuelModal .sheethead h2,#receiptArchiveModal .sheethead h2{flex:1;min-width:0;overflow-wrap:anywhere}#tripModal .close,#fuelModal .close,#receiptArchiveModal .close{flex:0 0 56px;width:56px;height:56px;min-width:56px;min-height:56px;display:grid;place-items:center;padding:0;background:#7bafe2;color:#091725;border:2px solid #7bafe2;border-radius:16px;font-size:36px;font-weight:900;line-height:1;opacity:1;touch-action:manipulation}#tripModal .close:focus-visible,#fuelModal .close:focus-visible,#receiptArchiveModal .close:focus-visible{outline:3px solid #fff;outline-offset:3px}#receiptArchiveModal{z-index:31}
.trip-success-card{text-align:center;padding:10px 0}.trip-success-check{width:72px;height:72px;border-radius:50%;margin:4px auto 14px;display:grid;place-items:center;background:#1c2e40;color:#a1c5e9;font-size:42px;font-weight:900}.trip-success-card h2{font-size:30px;margin:0 0 18px}.trip-success-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;text-align:left}.trip-success-grid>div{background:#0d1416;border:1px solid #27373a;border-radius:16px;padding:13px;min-width:0}.trip-success-grid small{display:block;color:var(--muted);font-size:11px;margin-bottom:5px}.trip-success-grid b{display:block;color:#fff;font-size:15px;overflow-wrap:anywhere}.trip-success-distance{grid-column:1/-1;text-align:center!important}.trip-success-distance b{font-size:36px!important;color:var(--teal)!important}.trip-success-actions{display:grid;gap:10px;margin-top:18px}.trip-success-actions button{min-height:56px;border-radius:17px;font-weight:900;font-size:16px}
@media(max-width:390px){.simplified-odo-card{padding:16px}.simplified-odo-card #physicalTripValue{height:92px;font-size:46px;padding-right:58px}.physical-input-unit{right:14px;font-size:15px}.trip-success-grid{grid-template-columns:1fr}.trip-success-distance{grid-column:auto}#tripStepLocation{padding:8px}#tripStepLocation .trip-location-box{padding:8px}#tripStepLocation .trip-location-actions .location-big{font-size:14px;padding-left:5px;padding-right:5px}}
@media(min-width:768px){.trip-sheet{padding-left:28px!important;padding-right:28px!important}.simplified-odo-card #physicalTripValue{font-size:72px}.trip-location-actions .location-big{min-height:64px;font-size:17px}}

#fuelReceiptModal{z-index:32;--trip-safe-top:env(safe-area-inset-top);--trip-safe-bottom:env(safe-area-inset-bottom)}#fuelReceiptModal .sheet{max-height:calc(100dvh - var(--trip-safe-top) - 12px);overflow-y:auto;overscroll-behavior:contain;padding-bottom:calc(18px + var(--trip-safe-bottom));scroll-padding-bottom:calc(24px + var(--trip-safe-bottom))}#fuelReceiptModal .sheethead{position:sticky;top:0;z-index:30;gap:12px;min-width:0;background:#14191e;padding:4px env(safe-area-inset-right) 8px env(safe-area-inset-left)}#fuelReceiptModal .sheethead h2{flex:1;min-width:0;overflow-wrap:anywhere}#fuelReceiptModal .close{flex:0 0 56px;width:56px;height:56px;min-width:56px;min-height:56px;display:grid;place-items:center;padding:0;background:#7bafe2;color:#091725;border:2px solid #7bafe2;border-radius:16px;font-size:36px;font-weight:900;line-height:1;opacity:1;touch-action:manipulation}#fuelReceiptModal .close:focus-visible{outline:3px solid #fff;outline-offset:3px}.event-actions .fuel-receipt-action,.event-actions .linkbtn{min-height:40px;font-size:12px;border-radius:10px;padding:7px 9px;white-space:normal}.event-actions .fuel-receipt-action{border:1px solid #436689;background:#192a3c;color:#a9c7e4}.event-actions{flex-wrap:wrap;justify-content:flex-end}#fuelReceiptModal .field select,#fuelReceiptModal .field input{width:100%;max-width:100%;font-size:16px;min-height:48px}#fuelReceiptModal .save{min-height:52px;width:100%}
/* 33.15: direct fuel entry is isolated from other kilometre controls */
#fuelModal .sheet{max-height:min(calc(100% - var(--trip-safe-top) - 12px),calc(100dvh - var(--trip-safe-top) - 12px));scroll-padding-bottom:calc(24px + env(safe-area-inset-bottom))}
#fuelModal .guide-section{padding:16px;margin-top:14px;scroll-snap-type:none}
#fuelModal .guide-head{margin-bottom:12px}#fuelModal .guide-head b{font-size:16px}#fuelModal .guide-head small{font-size:12px}
#fuelModal .sheethead{gap:8px;flex-wrap:wrap}
#fuelModal .fuel-keyboard-nav{flex:0 0 100%;display:flex;gap:8px}
#fuelModal .fuel-keyboard-nav button{flex:1;min-width:0;min-height:42px;border:1px solid #567391;border-radius:12px;background:#1f2c39;color:#cfe2f4;font-weight:800;touch-action:manipulation}
#fuelModal .fuel-keyboard-nav button:disabled{opacity:.4}
#fuelModal .fuel-done-head{flex:0 0 auto;min-height:44px;border:1px solid #567391;border-radius:12px;background:#1f2c39;color:#cfe2f4;padding:8px 10px;font-weight:800;font-size:15px}
#fuelModal .fuel-number-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:9px;align-items:end}
#fuelModal .fuel-number-label{grid-column:1/-1;font-size:13px;color:#dadde1;font-weight:800}
#fuelModal .fuel-number{min-width:0;width:100%;height:72px;border:2px solid #515e6a;border-radius:15px;background:#0b1315;color:white;padding:10px 13px;font-size:clamp(27px,8vw,39px);font-weight:850;font-variant-numeric:tabular-nums;outline:none;touch-action:manipulation}
#fuelModal .fuel-number:focus{border-color:#7bafe2;box-shadow:0 0 0 2px #50eec733}
#fuelModal .fuel-clear{min-height:56px;border:1px solid #4c5966;border-radius:13px;background:#252a2f;color:#f2f5f8;padding:8px 12px;font-weight:800}
#fuelModal .fuel-hint{display:block;margin-top:8px;color:#bec4c9;font-size:12px;line-height:1.5}
#fuelModal .odo-last{text-align:left;font-size:12px;margin-top:8px}
#fuelModal .fuel-total-card{margin-top:14px;border:1px solid #44688d;border-radius:17px;background:#151f29;padding:18px;display:grid;gap:5px}
#fuelModal .fuel-total-card span{font-size:13px;color:#d6dee6;font-weight:750}
#fuelModal .fuel-total-card strong{font-size:clamp(27px,8vw,37px);color:#abcdef;font-variant-numeric:tabular-nums}
#fuelModal .fuel-total-card small{font-size:11px;color:#bfc8d2}
#fuelModal .fuel-input-error{color:#ffabb4;font-size:13px;margin:8px 4px}
#fuelModal .fuel-input-error:empty{display:none}
#fuelModal #fuelDate,#fuelModal #fuelStation,#fuelModal #fuelNote{min-height:56px;font-size:16px;background:#0e1216;color:white;border:1px solid #34404a;border-radius:14px;padding:12px}
#fuelModal .fuel-date-next{width:100%;min-height:48px;margin-top:10px;touch-action:manipulation}
#fuelModal #fuelSaveButton{background:#c71e31;color:white;border:1px solid #ff6977;width:100%;min-height:58px;margin:12px 0;font-size:18px;font-weight:800;border-radius:16px}
#fuelPrompt,#needReceipt{color:white;background:#162534;border:1px solid #6d9ed0;border-radius:20px;text-align:center;padding:24px}
#fuelPrompt::backdrop,#needReceipt::backdrop{background:#000a}
#fuelPrompt button,#needReceipt button{display:inline-block;min-width:90px;min-height:48px;margin:4px}
#fuelPrompt button:first-of-type,#needReceipt button:first-of-type{background:var(--accent,#6fa7e0);color:#0a1219}
body.fuel-view .overview-intro{min-height:0}
body.fuel-view .overview-intro>.hero,body.fuel-view .dashboard-actions,
body.fuel-view .app>.action-row,body.fuel-view .app>.tabs,
body.fuel-view .smart-insight-grid{display:none}
#view-fuel .linkbtn{margin-block:8px}
#fuelHistory .event-actions a{margin:0}
#fuelHistory .event{grid-template-columns:38px minmax(0,1fr);overflow-wrap:anywhere}
#fuelHistory .right{grid-column:1/-1;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px}
#fuelHistory .event-actions{display:flex;flex-wrap:wrap}
#capacityLink{white-space:normal;text-align:left;font-size:13px}
#tankTrack[hidden],#tankRange[hidden],#capacityLink[hidden]{display:none}
@media(min-width:768px){#fuelModal .fuel-number{height:80px;font-size:40px}}
#oilHistoryCard .oil-hint{color:var(--muted);font-size:12px;line-height:1.5;margin:5px 0 12px}#oilHistoryCard .event-actions{display:flex;gap:6px}#oilHistoryCard button{min-height:44px;touch-action:manipulation}#oilHistoryModal input,#oilHistoryModal select,#oilHistoryModal textarea{min-height:52px;font-size:16px}#oilHistoryModal .sheet{max-height:calc(100dvh - env(safe-area-inset-top) - 12px);overflow-y:auto;padding-bottom:calc(20px + env(safe-area-inset-bottom))}#oilHistoryModal #oilHistoryError{color:#ffabb4;font-size:13px}#oilHistoryModal .sheethead{position:sticky;top:0;z-index:5;background:#14191e;padding-bottom:10px}#oilHistoryModal .close{flex:0 0 48px;min-width:48px;min-height:48px;background:#7bafe2;color:#091725;border:0;border-radius:14px;font-size:27px;font-weight:900;touch-action:manipulation}
body.oil-view .overview-intro>.hero,body.oil-view .dashboard-actions,body.oil-view .app>.action-row,body.oil-view .app>.tabs{display:none}
#oilHistoryCard h2{margin:0;font-size:24px}#oilHistoryCard .event{grid-template-columns:42px minmax(0,1fr);align-items:start}#oilHistoryCard .event-actions{grid-column:2;justify-content:flex-start;flex-wrap:wrap}#oilHistoryCard .event-actions button{min-width:44px}#oilHistoryCard .oil-details{min-width:0;overflow-wrap:anywhere}#oilHistoryCard .oil-note{white-space:pre-wrap}#oilHistoryModal textarea{width:100%;resize:vertical}
.smart-insight-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:14px 0}.smart-insight{padding:16px;border:1px solid rgba(112,157,203,.3);background:#141e27;border-radius:20px;min-width:0}.smart-insight strong{display:block;font-size:20px;margin:9px 0;overflow-wrap:anywhere}.smart-insight small{display:block;color:#bfc9d2;line-height:1.5}.smart-insight h3{font-size:15px;margin:0}.smart-insight .insight-warn{color:#f4c38b}#oilCheckForm{display:grid;gap:10px;margin:16px 0;padding:14px;border:1px solid rgba(112,157,203,.3);border-radius:17px}#oilCheckForm input,#oilCheckForm select{width:100%;padding:12px;background:#0c131a;color:#fff;border:1px solid #526c87;border-radius:10px}#oilCheckForm label{display:block;font-size:13px;color:#e5eaef}#oilCheckForm .save{margin-top:6px}.finance-month-nav{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:12px 0}.finance-month-nav button{width:40px;height:42px;border-radius:12px;border:1px solid #526c87;background:#182838;color:#eef5fc;font-size:20px;flex-shrink:0}.finance-month-nav button:disabled{opacity:.3;cursor:not-allowed}.finance-month-nav strong{margin:0;font-size:15px;text-align:center}.smart-insight .year-summary{border-top:1px solid #445c74;margin-top:16px;padding-top:14px}.smart-insight .year-summary strong{font-size:20px}#oilCheckForm select{min-height:46px} @media(max-width:400px){.smart-insight-grid{grid-template-columns:1fr}}
/* The first screen ends with the two primary actions. Other controls are still
   reachable by scrolling; short screens can grow with text or oil warnings. */
.overview-intro { min-height: calc(100svh - 84px - env(safe-area-inset-top) - env(safe-area-inset-bottom)) }
body.oil-view .overview-intro { min-height: 0 }
/* Vehicle overview */
.hero.vehicle-dashboard {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0;
  padding: clamp(15px, 4vw, 26px);
  background: radial-gradient(ellipse at 75% 18%, #112d49 0%, transparent 56%),
              linear-gradient(145deg, #0d2236, #071421 55%, #0a1a2a);
  border-color: #31557a;
}
.vehicle-dashboard::after { display: none }
.vehicle-dashboard .hero-copy { padding: 0 4px }
.vehicle-dashboard h2 { margin: 6px 0 9px }
.vehicle-dashboard .odo strong { font-size: clamp(34px, 10vw, 52px) }
.vehicle-dashboard .hero-consumption { margin-top: 9px }
.vehicle-dashboard .since-full { margin-top: 4px; font-size: 12px; color: #d3d9df }
.vehicle-dashboard .hero-car { width: 80%; max-width: 365px; justify-self: center }
.vehicle-dashboard .hero-car img { width: 100%; max-height: clamp(112px, 18dvh, 225px); object-fit: contain; transform: scale(1.1) }
.vehicle-gauge {
  display: grid;
  grid-template-columns: 23px minmax(0, 1fr);
  gap: 8px;
  padding: 8px 0;
  border-bottom: 1px solid #3d546c;
}
.vehicle-gauge svg, .vehicle-stats svg { width: 21px; height: 21px; color: #5794d2 }
.vehicle-gauge.oil svg { color: #ffbd37 }
.gauge-heading { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 2px 6px; line-height: 1.25 }
.gauge-heading strong { font-size: 15px }
.gauge-heading span, .vehicle-gauge small { font-size: 12px }
.vehicle-gauge small { display: block; line-height: 1.4; color: #f2f5f7 }
.gauge-track { height: 12px; border: 1px solid #677a8d; border-radius: 8px; margin: 5px 0 4px; background: #162839; overflow: hidden }
.gauge-fill { display: block; height: 100%; border-radius: inherit; background: #6ea5dc }
.gauge-track[data-tone="orange"] .gauge-fill { background: #ffb321 }
.gauge-track[data-tone="red"] { border-color: #ff817a; background: #592a28 }
.gauge-track[data-tone="red"] .gauge-fill { background: #ff796d }
.vehicle-gauge .oil-warning { color: #ffbab3; font-weight: 750 }
.vehicle-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); margin: 10px -5px 0; text-align: center }
.vehicle-stats > div { padding: 0 4px; min-width: 0; display: flex; flex-direction: column; justify-content: space-between }
.vehicle-stats > div + div { border-left: 1px solid #4e6a85 }
.vehicle-stats dt { display: flex; align-items: center; justify-content: center; gap: 4px; font-size: 11px; font-weight: 700; line-height: 1.2 }
.vehicle-stats dt svg { width: 17px; height: 17px; flex: none }
.vehicle-stats dd { margin: 5px 0 0; font-size: clamp(15px, 4.7vw, 23px); line-height: 1.2; font-weight: 800; overflow-wrap: anywhere; font-variant-numeric: tabular-nums }
.vehicle-stats > div:last-child dd { color: #64a0dd }
.dashboard-actions { display: grid; gap: 8px; margin: 11px 0 }
.dashboard-actions .trip-primary { min-height: clamp(50px, 7.2dvh, 66px); border-radius: 21px; background: linear-gradient(110deg, #71a8e0, #2472bf) }
@media (max-width: 560px) {
  .overview-intro .topbar { padding-block: 5px 12px }
  .hero.vehicle-dashboard { padding-block: 14px 12px }
  .vehicle-dashboard .hero-consumption { margin-top: 6px }
  .vehicle-gauge { padding-block: 5px }
  .gauge-track { margin-block: 3px }
  .vehicle-stats { margin-top: 8px }
  .dashboard-actions .trip-primary { min-height: clamp(48px, 6.6dvh, 60px) }
}
@media (max-height: 810px) and (max-width: 560px),
       (display-mode: standalone) and (max-height: 900px) and (max-width: 560px) {
  .vehicle-dashboard .hero-car img { max-height: clamp(94px, calc(40svh - 172px), 145px) }
  .hero.vehicle-dashboard { padding-block: 11px }
  .vehicle-dashboard h2 { margin: 4px 0 5px }
  .vehicle-dashboard .hero-consumption { margin-top: 5px }
  .vehicle-dashboard .since-full { margin-top: 2px }
  .vehicle-gauge { padding-block: 3px }
  .vehicle-stats { margin-top: 7px }
  .dashboard-actions { margin-top: 8px; gap: 6px }
  .dashboard-actions .trip-primary { min-height: 46px }
  .bottom-nav { padding-block: 4px calc(4px + env(safe-area-inset-bottom)) }
  .bottom-nav .nav-item { min-height: 48px }
  .overview-intro { min-height: calc(100svh - 64px - env(safe-area-inset-top) - env(safe-area-inset-bottom)) }
  .overview-intro .topbar { padding-block: 1px 6px }
}
@media (max-height: 690px) and (max-width: 560px) {
  .hero.vehicle-dashboard { padding-block: 9px }
  .vehicle-dashboard .hero-car img { max-height: 88px }
  .vehicle-dashboard .odo strong { font-size: 34px }
  .vehicle-stats dt { font-size: 11px }
  .dashboard-actions { margin-top: 6px }
  .dashboard-actions .trip-primary { min-height: 44px }
}
@media (max-width: 360px) {
  .vehicle-stats dt { flex-wrap: wrap }
  .gauge-heading span { font-size: 11px }
}

:root{--huis-blue:#406488;--huis-red:#cc5d4e;--huis-leaf:#879e48}
body .hero.vehicle-dashboard{background:radial-gradient(ellipse at 75% 22%,#304e6c,transparent 58%),linear-gradient(145deg,#19324b,#101e2d);border-color:#496b8c}
.vehicle-dashboard .hero-copy{width:100%;min-width:0}
.vehicle-dashboard .meters{display:grid;grid-template-columns:1fr 1fr;align-items:end;gap:8px}
.meters>div+div{padding-left:12px;border-left:1px solid #587390}
.vehicle-dashboard .meters .eyebrow{font-size:clamp(10px,2.7vw,13px);letter-spacing:.08em;color:#bedafe}
.vehicle-dashboard .meters .odo{display:flex;align-items:baseline;gap:4px;margin:6px 0 0;white-space:nowrap;line-height:1.1}
.vehicle-dashboard .meters .odo strong{font-size:clamp(23px,8vw,46px);letter-spacing:-.04em}
.vehicle-dashboard .meters .odo span{font-size:clamp(12px,3vw,18px)}
#rangeKm,.vehicle-stats>div:last-child dd{color:#c1d989}
.dashboard-actions button.trip-primary{background:linear-gradient(115deg,#41688f,#315274);border-color:#6b91b6;color:white;box-shadow:0 6px 18px #09111b55}
.dashboard-actions button.trip-primary+button{background:linear-gradient(115deg,#b14c40,#9f4136);border-color:#e88a7c}
.gauge-track[data-tone="green"] .gauge-fill{background:#a6c85b}
#reportResults summary{cursor:pointer;font-weight:700;padding:10px 0}
#reportResults progress{display:block;width:100%;height:12px;accent-color:var(--huis-leaf);margin:10px 0}
#reportResults .reviewActions{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}
#reportResults button.linkbtn{padding:10px 12px;border-radius:12px;min-height:44px;white-space:normal;max-width:100%;font-size:14px}
#reportResults .current{background:var(--huis-blue);color:white}
#reportResults .danger{color:#ffb1a6;border-color:var(--huis-red)}
#reportResults button:disabled{opacity:.45}
#reviewFocus,#reportResults{scroll-margin-top:74px}
#reportResults article{padding:10px;border-width:1px;background:#101c29}
#reportResults small{display:block;color:#b1c6dc;margin-top:8px}
#editPreview{font-weight:700;color:#c1d989}
@media(max-width:360px){.vehicle-dashboard .meters .odo strong{font-size:7vw}.meters>div+div{padding-left:6px}}


.oil-last{grid-column:1/-1;display:grid;grid-template-columns:1fr auto;align-items:center;gap:3px 6px;padding:8px 11px;background:#0c1d2c;border:1px solid #416078;border-radius:11px;font-size:13px;font-weight:650}
.oil-last b{font-size:12px;color:#c0d987}
.oil-last strong{grid-column:2;grid-row:1/3;text-align:right}
.oil-last:not(:has(time[datetime])) b{grid-column:1/-1;color:#c3d1de}
@media(max-width:560px){
  .vehicle-gauge.oil{row-gap:5px}
  .vehicle-dashboard .hero-car img{max-height:clamp(83px,calc(34svh - 126px),160px)}
}
@media(max-width:560px) and (max-height:740px){
  .oil-last{padding:4px 8px;font-size:12px;gap:2px 4px}
  .vehicle-dashboard .hero-car img{max-height:76px}
  .vehicle-dashboard h2{margin-block:1px 3px}
  .vehicle-gauge small{line-height:1.2}
  .vehicle-dashboard .meters .odo{margin-top:2px}
  .vehicle-dashboard .vehicle-stats dd{margin-top:2px}
  .vehicle-dashboard .vehicle-stats{margin-top:4px}
}
@media(max-width:359px){.oil-last strong{grid-column:1/-1;grid-row:auto;text-align:left}}
</style>
</head>
<body>
<div class="app">
  <div class="offline-banner" id="offlineBanner">Geen verbinding — de app-interface blijft beschikbaar; opslaan en synchroniseren hervatten zodra je weer online bent.</div>
  <div class="overview-intro">
  <div class="topbar">
    <div class="brand"><div class="brand-mark"><img src="huisplan-icon-192.png?v=3410" alt="Huisplan-logo" width="48" height="48" style="display:block;width:100%;height:100%;border-radius:16px"></div><div><h1>Rit & Tank</h1><small id="fuelType">Benzine</small></div></div>
    <button class="iconbtn" onclick="openSettings()" aria-label="Instellingen"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.9l.1.1-2.8 2.8-.1-.1a1.7 1.7 0 0 0-1.9-.3 1.7 1.7 0 0 0-1 1.6v.2h-4V21a1.7 1.7 0 0 0-1-1.6 1.7 1.7 0 0 0-1.9.3l-.1.1L4.2 17l.1-.1a1.7 1.7 0 0 0 .3-1.9A1.7 1.7 0 0 0 3 14H2.8v-4H3a1.7 1.7 0 0 0 1.6-1 1.7 1.7 0 0 0-.3-1.9L4.2 7 7 4.2l.1.1a1.7 1.7 0 0 0 1.9.3 1.7 1.7 0 0 0 1-1.6v-.2h4V3a1.7 1.7 0 0 0 1 1.6 1.7 1.7 0 0 0 1.9-.3l.1-.1L19.8 7l-.1.1a1.7 1.7 0 0 0-.3 1.9 1.7 1.7 0 0 0 1.6 1h.2v4H21a1.7 1.7 0 0 0-1.6 1Z"/></svg></button>
  </div>


  <section class="hero vehicle-dashboard" aria-label="Voertuigoverzicht">
    <div class="hero-copy"><h2 id="vehicleName">Mijn auto</h2>
      <div class="meters"><div><div class="eyebrow">Kilometerstand</div><div class="odo"><strong id="odometer">—</strong><span>km</span></div></div>
      <div><div class="eyebrow">Actieradius</div><div class="odo"><strong id="rangeKm">—</strong><span>km</span></div></div></div></div>
    <div class="hero-car"><img src="captur-2014.png" alt="Zilvergrijze Renault Captur uit 2014, illustratieve afbeelding" width="1536" height="1024" fetchpriority="high"></div>

    <div class="vehicle-gauge"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 21V3h11v18M2 21h15M7 6h5v6H7zM15 8h2l2 3v6a1.5 1.5 0 0 0 3 0v-5l-3-3"/></svg><div>
      <div class="gauge-heading"><strong>Brandstof in tank</strong><span id="tankEstimate"></span></div>
      <div class="gauge-track" id="tankTrack" aria-hidden="true"><i class="gauge-fill"></i></div>
      <button hidden class="linkbtn" id="capacityLink" onclick="editCapacity()">Vul de tankinhoud in bij Instellingen</button>
      <small id="tankRange">Onvoldoende gegevens voor schatting</small>
    </div></div>
    <div class="vehicle-gauge oil"><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2C9 6 4 12 4 16a8 8 0 0 0 16 0c0-4-5-10-8-14Z"/><path d="M8 16a4 4 0 0 0 4 4"/></svg><div>
      <div class="gauge-heading"><strong>Motorolie</strong><span id="oilNext"></span></div>
      <div class="gauge-track" id="oilTrack" aria-hidden="true"><i class="gauge-fill"></i></div>
      <small id="oilEstimateDetail">Onvoldoende gegevens voor schatting</small>
      <small class="oil-warning" id="oilDashboardWarning" role="status"></small>
    </div>
      <div class="oil-last"><b id="lastOilLabel">Nog geen goede controle geregistreerd</b>
        <time id="lastOilDate"></time><strong id="lastOilDistance"></strong>
      </div>
    </div>
    <dl class="vehicle-stats">
      <div><dt><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2 19a10 10 0 1 1 20 0M12 14l4-5M4 13l2 1M8 8l1 2m3-4v2m8 5-2 1"/><circle cx="12" cy="15" r="1.5"/></svg>Jaarverbruik</dt><dd id="yearEfficiency">—</dd></div>
      <div><dt><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="15" cy="5" rx="6" ry="2.5"/><path d="M9 5v4m12-4v9c0 2-3 3-6 3"/><ellipse cx="8" cy="12" rx="6" ry="2.5"/><path d="M2 12v6c0 4 12 4 12 0v-6m-12 3c0 4 12 4 12 0"/></svg><span>Kosten per km<br>(geschat)</span></dt><dd id="yearCostKm">—</dd></div>
      <div><dt><svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v18m-5 0h10M3 7l9-2 9 2M5 7l-4 8h8L5 7Zm14 0-4 8h8l-4-8Z"/></svg><span title="Geschat jaarsaldo na zakelijke brandstofkosten">Netto over<br>(<span id="vehicleYear"></span>)</span></dt><dd id="yearNet">—</dd></div>
    </dl>
  </section>

  <div class="dashboard-actions">
    <button class="trip-primary" onclick="openPdfSelector()">📄 PDF-ritregistratie</button>
    <button class="trip-primary" onclick="smartTripAction()"><svg viewBox="0 0 24 24" fill="currentColor"><path d="m9 6 9 6-9 6V6Z"/></svg><span id="tripPrimaryLabel">Rit starten</span></button>
  </div>
  </div>
  <div class="action-row"><button class="action-secondary" onclick="openFuel()"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M5 21V4h10v17M3 21h14M7 7h6v5H7zM15 8h2l2 2v7a2 2 0 0 0 4 0v-5l-2-2"/></svg><span>Tankbeurt</span></button><button class="action-secondary" onclick="openKm()"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M4 19a8 8 0 1 1 16 0H4Z"/><path d="m12 17 4-5M7 16l-1-1m11-1 1-1m-6-2V9"/></svg><span>KM bijwerken</span></button></div>

  <div class="tabs"><button class="tab" data-period="day">Dag</button><button class="tab" data-period="week">Week</button><button class="tab active" data-period="month">Maand</button><button class="tab" data-period="year">Jaar</button></div>

  <section class="smart-insight-grid" aria-label="Oliecontrole en financieel maandoverzicht">
    <article class="smart-insight"><h3>🛢️ Motoroliepeil</h3><strong id="smartOilStatus">Laden…</strong><small id="smartOilDetail">Oliecontroleadvies op basis van je onderhoudshistorie.</small><small id="smartOilConsumption">Geschat bijvulverbruik: onvoldoende gegevens</small></article>
    <article class="smart-insight"><h3>💶 Saldo na brandstof · maand</h3>
      <div class="finance-month-nav" aria-label="Maand kiezen voor financieel overzicht">
        <button id="financePrevMonth" type="button" aria-label="Vorige maand" onclick="stepFinanceMonth(-1)">‹</button>
        <strong id="financeSelectedMonth" aria-live="polite">Deze maand</strong>
        <button id="financeNextMonth" type="button" aria-label="Volgende maand" onclick="stepFinanceMonth(1)">›</button>
      </div>
      <strong id="smartNetBalance">Laden…</strong>
      <small id="smartNetDetails">Zakelijke kilometers × vergoeding minus geschatte zakelijke brandstofkosten.</small>
      <small id="smartNetNote">Dit is geen nettowinst of fiscale berekening.</small>
      <div class="year-summary"><h3 id="financeYearTitle">Jaartotaal · 2026</h3><strong id="financeYearBalance">—</strong><small id="financeYearDetails">Vanaf eerste registratie dit jaar t/m vandaag.</small></div>
    </article>
  </section>
  <div class="view active" id="view-auto">
    <div class="period-title"><h3 id="periodLabel">Deze maand</h3><span id="fuelCount"></span></div>
    <section class="kpis">
      <div class="kpi em"><div class="ico">🛣️</div><b id="kpiKm">—</b><span>Kilometers</span></div>
      <div class="kpi"><div class="ico">⛽</div><b id="kpiLiters">—</b><span>Getankt</span></div>
      <div class="kpi"><div class="ico">📉</div><b id="kpiL100">—</b><span id="kpiKmPerLiter" class="kpi-kmpl">—</span><span>Werkelijk L/100 km</span></div>
      <div class="kpi"><div class="ico">💶</div><b id="kpiCost">—</b><span>Brandstofkosten</span></div>
      <div class="kpi"><div class="ico">🏷️</div><b id="kpiPrice">—</b><span>Gem. prijs/liter</span></div>
      <div class="kpi"><div class="ico">📊</div><b id="kpiCost100">—</b><span>Werkelijk €/100 km</span></div>
    </section>
    <section class="fullavg"><div><small>VOLLE-TANK GEMIDDELDE</small><br><b id="fullAvgVal">—</b><span id="fullAvgKmPerLiter" class="fullavg-kmpl">—</span></div><div id="fullAvgInfo">Nog geen complete cyclus</div></section>
    <section class="card"><div class="cardhead"><h3>Verloop</h3><div class="seg"><button class="active" data-metric="km">km</button><button data-metric="liters">L</button><button data-metric="cost">€</button><button data-metric="l100">L/100</button></div></div><div class="chart-scroll"><div class="chart" id="chart"></div></div></section>
    <section class="card"><div class="cardhead"><h3>📍 Tankstations</h3><span style="color:var(--muted);font-size:12px" id="stationCount"></span></div><div class="station-list" id="stationStats"></div></section>
    <section class="card"><div class="cardhead"><h3>Recente registraties</h3><span style="color:var(--muted);font-size:12px" id="eventCount"></span></div><div class="history" id="history"></div></section>
  </div>

  <div class="view" id="view-oil" aria-labelledby="oilPageTitle">
    <section class="card" id="oilHistoryCard">
      <div class="cardhead"><h2 id="oilPageTitle">Motorolie</h2></div>
      <p class="oil-hint">Olie bijvullen of verversen, thuis of onderweg. Los van tanken en ritten.</p>
      <button type="button" class="save" id="oilAddButton" onclick="openOilEntry()">+ Oliebeurt toevoegen</button>
      <form id="oilCheckForm" onsubmit="saveOilLevelCheck(event)">
        <strong>Peil gecontroleerd (zonder bijvullen)</strong>
        <label for="oilCheckDate">Datum</label><input id="oilCheckDate" type="date" required>
        <label for="oilCheckOdometer">Werkelijke kilometerstand</label><input id="oilCheckOdometer" type="number" min="0" max="999999" step="1" inputmode="numeric" required>
        <label for="oilCheckLevel">Uitkomst peilcontrole</label>
        <select id="oilCheckLevel" required>
          <option value="">Kies een uitkomst…</option>
          <option value="normal">Peil goed (tussen min. en max.)</option>
          <option value="low">Peil laag (bij minimum)</option>
          <option value="below_min">Onder minimum — bijvullen nodig</option>
          <option value="high">Peil boven maximum</option>
          <option value="unreadable">Niet goed afleesbaar</option>
          <option value="recheck">Controle herhalen</option>
          <option value="other">Overige opmerking</option>
        </select>
        <label for="oilCheckNote">Eigen toelichting (optioneel)</label><input id="oilCheckNote" maxlength="500" placeholder="Bijv. motor koud, auto vlak geparkeerd">
        <button class="save" type="submit" id="oilCheckSave">Peil gecontroleerd</button>
        <small id="oilCheckMessage" role="status">Een peilcontrole verandert geen kilometerstand of oliebeurt.</small>
        <div id="oilCheckHistory"></div>
      </form>
      <h3>Onderhoudshistorie</h3>
      <p class="oil-hint">Alle oliebeurten · nieuwste eerst</p>
      <div class="history" id="oilHistoryList"><div class="empty">Onderhoudshistorie laden…</div></div>
    </section>
  </div>

  <div class="view" id="view-fuel">
    <section class="card">
      <h2>Tankbeurten</h2>
      <button class="save" onclick="openFuel()">Nieuwe tankbeurt</button>
      <button class="linkbtn" onclick="openReceiptArchive()">Bonnenarchief</button>
      <div class="history" id="fuelHistory"></div>
    </section>
  </div>
  <div class="view" id="view-business">
    <section class="biz-hero" id="bizHero"><div class="eyebrow">RITTENREGISTRATIE · FISCALE MODUS</div><h3 id="bizHeroTitle">Geen actieve rit</h3><p id="bizHeroInfo">Start een rit en leg bij ieder adres je actuele locatie en kilometerstand vast.</p><div id="bizHeroActions"></div></section>
    <div class="period-title"><h3>Zakelijk · <span id="bizPeriodLabel">deze maand</span></h3><span id="bizTripCount"></span></div>
    <section class="biz-kpis fiscal-grid">
      <div class="kpi em"><div class="ico">💼</div><b id="bizKm">—</b><span>Zakelijke km</span></div>
      <div class="kpi"><div class="ico">🏠</div><b id="bizPrivateKm">—</b><span>Privé km</span></div>
      <div class="kpi"><div class="ico">🚗</div><b id="bizTrips">—</b><span>Ritten</span></div>
      <div class="kpi"><div class="ico">📍</div><b id="bizStops">—</b><span>Locatiemomenten</span></div>
      <div class="kpi"><div class="ico">↔️</div><b id="bizAvg">—</b><span>Gem. km/rit</span></div>
      <div class="kpi"><div class="ico">📅</div><b id="bizPrivateYear">—</b><span>Privé km dit jaar</span></div>
    </section>
    <div class="smart-place-bar"><button onclick="openKnownPlaces()">📌 Bekende plekken & slimme regels</button></div>
    <div class="tax-note">Iedere nieuwe registratie is een zakelijke rit met een privéauto. De rit blijft actief totdat je zelf een volgende locatie vastlegt of de rit afsluit.</div>
    <section class="card"><div class="cardhead"><h3>Ritten in deze periode</h3><div class="export-actions"><a class="maplink" id="bizCsvLink" onclick="openPdfSelector(event,'csv')" href="api/business.csv">CSV</a><a class="maplink pdf-link" id="bizPdfLink" onclick="openPdfSelector(event)" href="api/business.pdf?period=month">PDF</a></div></div><div id="businessHistory"></div></section>
    <section class="card"><div class="cardhead"><h3>🧾 Wijzigingslogboek</h3><span style="color:var(--muted);font-size:11px">laatste 24</span></div><div class="audit-list" id="auditHistory"></div></section>
  </div>
</div>
<nav class="bottom-nav" aria-label="Hoofdnavigatie">
  <button class="nav-item view-tab active" data-view="auto"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 11.5 12 4l9 7.5V21h-6v-6H9v6H3v-9.5Z"/></svg><span>Overzicht</span></button>
  <button class="nav-item view-tab" data-view="business"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M5 3h14v18H5zM8 7h8M8 11h8M8 15h5"/></svg><span>Ritten</span></button>
  <button class="nav-item view-tab" data-view="fuel"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M5 21V4h10v17M3 21h14M7 7h6v5H7zM15 8h2l2 2v7a2 2 0 0 0 4 0v-5l-2-2"/></svg><span>Tanken</span></button>
  <button class="nav-item view-tab" data-view="oil"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M12 3C10 6 5 11 5 15a7 7 0 0 0 14 0c0-4-5-9-7-12Z"/><path d="M8 15a4 4 0 0 0 4 4"/></svg><span>Olie</span></button>
  <button class="nav-item" onclick="openSettings()"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="3"/><path d="M19 12a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM12 2v3m0 14v3M2 12h3m14 0h3"/></svg><span>Meer</span></button>
</nav>
<div class="toast" id="toast"></div>
<div class="modal" id="pdfPeriodModal"><div class="sheet"><div class="sheethead"><h2>Controle zakelijke kilometerdeclaratie</h2><button class="close" onclick="closeModal('pdfPeriodModal')">✕</button></div><p>Controle op ontbrekende of opvallende ritgegevens vóór export.</p><label>Periode<select id="pdfRange" onchange="$('pdfMonthLabel').hidden=this.value==='year';runReportValidation()"><option value="month">Eén maand</option><option value="year">Heel jaar</option></select></label><label>Jaar<input id="pdfYear" type="number" min="1900" max="9998" step="1" list="pdfYears" oninput="scheduleReportValidation()"></label><datalist id="pdfYears"></datalist><label id="pdfMonthLabel">Maand<select id="pdfMonth" onchange="runReportValidation()"></select></label><p>Ritten worden ingedeeld op vertrekdatum. Tellerstandgaten tussen aparte zakelijke ritten zijn toegestaan.</p><div id="reportResults" aria-live="polite"></div><p id="pdfPeriodError" role="alert"></p><button class="save" id="reportExportButton" disabled onclick="confirmPdfPeriod()">PDF genereren</button></div></div>
<div class="modal" id="reportWarningModal"><div class="sheet"><div class="sheethead"><h2>Aandachtspunten</h2><button class="close" onclick="closeModal('reportWarningModal')">✕</button></div><p id="reportWarningText"></p><button class="linkbtn" onclick="closeModal('reportWarningModal')">Terug naar controle</button><button class="save" id="reportWarningContinue" onclick="generateCheckedReport(true)">Toch PDF genereren</button></div></div>
<div class="modal" id="pdfModal"><div class="sheet"><div class="pdf-toolbar"><div class="sheethead"><h2>PDF-ritregistratie</h2><button class="linkbtn" onclick="closePdfPreview()">Sluiten ✕</button></div><div class="settings-actions"><button class="linkbtn" id="pdfShare" onclick="sharePdf()" disabled>Delen / andere app</button><button class="linkbtn" id="pdfPrint" onclick="printPdfPreview()" disabled>Afdrukken</button><a class="linkbtn" id="pdfDownload" hidden>Download PDF</a><button class="linkbtn" id="pdfDrive" onclick="archivePdf()" disabled>Google Drive</button></div><p id="pdfStatus" role="status">PDF voorbereiden…</p></div><div id="pdfPages" aria-label="Voorbeeld rittenregistratie"></div></div></div>

<div class="modal" id="fuelModal"><div class="sheet" id="fuelSheet"><div class="grab"></div><div class="sheethead"><h2>⛽ Tankbeurt</h2><button type="button" class="fuel-done-head" onclick="fuelDone()">Gereed</button><button type="button" class="close" aria-label="Sluiten" onclick="closeModal('fuelModal')"><span aria-hidden="true">✕</span></button><div id="fuelKeyboardNav" class="fuel-keyboard-nav" role="group" aria-label="Navigatie tussen tankvelden" hidden><button type="button" id="fuelKeyboardPrev" onpointerdown="event.preventDefault()" onclick="fuelFocusRelative(-1)">↑ Vorig</button><button type="button" id="fuelKeyboardNext" onpointerdown="event.preventDefault()" onclick="fuelFocusRelative(1)">↓ Volgend</button></div></div>
  <div class="guide-section active" id="fuelStepOdo"><div class="guide-head"><span class="step-badge">1</span><b>Kilometerstand</b><small>Gehele kilometers</small></div><div class="fuel-number-row"><label class="fuel-number-label" for="fuelOdo">Werkelijke tellerstand (km)</label><input id="fuelOdo" class="fuel-number" type="text" inputmode="numeric" enterkeyhint="next" autocomplete="off" autocorrect="off" spellcheck="false" onfocus="fuelSelectAll(this)" onclick="fuelSelectAll(this)" onbeforeinput="fuelBeforeInput(event,'odometer')" oninput="fuelInput(event,'odometer')" onkeydown="fuelAdvance(event,'fuelLitersInput')"><button type="button" class="fuel-clear" onclick="fuelClear('odometer')">Wissen</button></div><small class="fuel-hint">Tik om de vorige waarde volledig te vervangen.</small><div class="odo-last" id="fuelOdoLast"></div></div>
  <div class="guide-section" id="fuelStepLiters"><div class="guide-head"><span class="step-badge">2</span><b>Liters</b><small>Liters met 2 decimalen</small></div><div class="fuel-number-row"><label class="fuel-number-label" for="fuelLitersInput">Liters</label><input id="fuelLitersInput" class="fuel-number" type="text" inputmode="numeric" enterkeyhint="next" autocomplete="off" autocorrect="off" spellcheck="false" onfocus="fuelSelectAll(this)" onclick="fuelSelectAll(this)" onbeforeinput="fuelBeforeInput(event,'liters')" oninput="fuelInput(event,'liters')" onkeydown="fuelAdvance(event,'fuelPriceInput')"><button type="button" class="fuel-clear" onclick="fuelClear('liters')">Wissen</button></div><small class="fuel-hint">4300 wordt 43,00 L. Tik om het voorstel te vervangen.</small></div>
  <div class="guide-section" id="fuelStepPrice"><div class="guide-head"><span class="step-badge">3</span><b>Prijs per liter</b><small>3 decimalen</small></div><div class="fuel-number-row"><label class="fuel-number-label" for="fuelPriceInput">€ per liter</label><input id="fuelPriceInput" class="fuel-number" type="text" inputmode="numeric" enterkeyhint="next" autocomplete="off" autocorrect="off" spellcheck="false" onfocus="fuelSelectAll(this)" onclick="fuelSelectAll(this)" onbeforeinput="fuelBeforeInput(event,'price')" oninput="fuelInput(event,'price')" onkeydown="fuelAdvance(event,'fuelStation')"><button type="button" class="fuel-clear" onclick="fuelClear('price')">Wissen</button></div><small class="fuel-hint">2400 wordt € 2,400. Tik om het voorstel te vervangen.</small></div>
  <div class="fuel-total-card" aria-live="polite"><span>Berekend totaalbedrag</span><strong id="fuelTotal">€ 0,00</strong><small>Alleen eindbedrag afgerond op centen</small></div>
  <p id="fuelInputError" class="fuel-input-error" role="alert"></p>
  <div class="guide-section" id="fuelStepLocation"><div class="guide-head"><span class="step-badge">4</span><b>Tankstation / locatie</b><small>GPS of handmatig</small></div><div class="station-input"><input id="fuelStation" list="stations" enterkeyhint="next" onkeydown="fuelAdvance(event,'fuelAddress')" placeholder="Typ handmatig of gebruik 📍"><button class="locate" type="button" onclick="findStations()" aria-label="Gebruik huidige locatie">📍</button></div><datalist id="stations"></datalist><div class="location-status" id="locationStatus">Tik op 📍 om tankstations in de buurt te zoeken.</div><div class="station-results" id="stationResults"></div><div class="google-attrib" id="googleAttrib" style="display:none">Resultaten via <b translate="no">Google Maps</b></div></div>
  <div class="field"><label for="fuelAddress">Tankstationadres (straat, huisnummer, plaats; postcode indien beschikbaar)</label><input id="fuelAddress" maxlength="220" enterkeyhint="next" onkeydown="fuelAdvance(event,'fuelNote')" placeholder="Straat 12, 1234 AB Plaats" autocomplete="street-address"><small>Controleer straat, huisnummer en plaats. Onbekende gegevens worden niet ingevuld; corrigeer zo nodig bij de rit.</small></div>
  <div class="guide-section" id="fuelStepFinish"><div class="guide-head"><span class="step-badge">5</span><b>Afronden</b><small>Controleer en sla op</small></div><div class="toggle" style="margin-top:0"><div><b>Volgetankt</b><div style="color:var(--muted);font-size:11px">Nodig voor betrouwbaar werkelijk verbruik</div></div><label class="switch"><input id="fuelFull" type="checkbox" checked><span class="slider"></span></label></div><div class="field"><label>Notitie (optioneel)</label><input id="fuelNote" maxlength="200" enterkeyhint="next" onkeydown="fuelAdvance(event,'fuelDate')" placeholder="Bijv. snelweg, vakantie..."></div></div>
  <div class="guide-section guide-date" id="fuelStepDate"><div class="guide-head"><span class="step-badge">6</span><b>Datum & tijd</b><small>Staat standaard op nu; wijzig zo nodig</small></div><div class="field" style="margin-top:0"><label for="fuelDate">Datum & tijd van deze tankbeurt</label><input id="fuelDate" type="datetime-local" enterkeyhint="done" onkeydown="fuelAdvance(event)"></div></div>
  <input hidden id="fuelCamera" type="file" accept="image/*" capture="environment">
  <dialog id="needReceipt" aria-labelledby="needTitle">
    <h3 id="needTitle">Scan eerst de tankbon</h3>
    <p>Zonder tankbon kun je deze tankbeurt niet opslaan.</p>
    <button class="linkbtn" onclick="$('needReceipt').close();$('fuelCamera').click()">Camera openen</button>
    <button class="linkbtn" onclick="$('needReceipt').close()">Annuleren</button>
  </dialog>
  <div id="scanStatus" role="status"></div>
  <dialog id="fuelPrompt" aria-labelledby="fuelQuestion">
    <h3 id="fuelQuestion">Tankbon koppelen?</h3><p>Bij Ja wordt de tankbeurt direct opgeslagen als de invoer klopt.</p>
    <button class="linkbtn" onclick="chooseFuelPhoto(true)">Ja</button>
    <button class="linkbtn" onclick="chooseFuelPhoto(false)">Nee</button>
  </dialog>
  <button class="save" type="button" id="fuelSaveButton" onclick="saveFuel()">OPSLAAN</button><div id="fuelConflictWarning" hidden role="alert" style="margin-top:14px;padding:14px;border:2px solid #b97517;border-radius:12px;background:#fff4db;color:#37260b"><strong>⚠️ Kilometerconflict — historische tankbon</strong><p>De ingevoerde kilometerstand botst met de volgende registratie(s):</p><ul id="fuelConflictDetails" style="padding-left:22px"></ul><p>Je kunt deze tankbon bewust opslaan. Hij wordt gemarkeerd als kilometerconflict; onbetrouwbare afstanden en verbruikscycli worden niet meegerekend. De actuele tellerstand verandert niet.</p><button class="save" type="button" onclick="saveFuelConfirmed()">Ja, ondanks kilometerconflict opslaan</button><button class="linkbtn" type="button" onclick="clearFuelConflictWarning()">Terug naar tankbon</button></div>
</div></div>

<div class="modal" id="kmModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>🛣️ Kilometerstand</h2><button class="close" onclick="closeModal('kmModal')">✕</button></div><input id="kmOdo" type="hidden"><div class="guide-section active" id="kmStepOdo"><div class="guide-head"><span class="step-badge">1</span><b>Nieuwe kilometerstand</b><small>Laatste stand is vooringesteld</small></div><div class="odo-wheelbox" id="kmOdoWheels"></div><div class="odo-live"><b id="kmOdoDisplay">—</b><span>km</span></div><div class="odo-last" id="kmOdoLast"></div><button class="guide-next" type="button" onclick="guideTo('kmStepRest')">Verder →</button></div><div class="guide-section" id="kmStepRest"><div class="field" style="margin-top:0"><label>Datum & tijd</label><input id="kmDate" type="datetime-local"></div><div class="field"><label>Notitie (optioneel)</label><input id="kmNote" maxlength="200" placeholder="Bijv. thuiskomst, zakelijke rit..."></div><button class="save" onclick="saveKm()">Kilometerstand opslaan</button></div></div></div>

<div class="modal" id="tripModal"><div class="sheet trip-sheet"><div class="grab"></div><div class="sheethead"><h2 id="tripModalTitle">💼 Zakelijke rit</h2><button type="button" class="close" aria-label="Sluiten" onclick="closeModal('tripModal')"><span aria-hidden="true">✕</span></button></div>
  <section class="physical-card simplified-odo-card" id="physicalTripCard" aria-labelledby="physicalTripHeading">
    <div class="physical-kicker" id="physicalModeKicker">Kilometerstand</div>
    <h3 id="physicalTripHeading">Kilometerstand</h3>
    <div class="physical-startline" id="physicalStartRow"><span id="physicalStartLabel">Startstand</span><b id="physicalStart">—</b></div>
    <label class="physical-input-label" id="physicalTripInputLabel" for="physicalTripValue">Werkelijke tellerstand</label>
    <div class="physical-input-wrap"><input id="physicalTripValue" type="text" inputmode="numeric" enterkeyhint="done" autocomplete="off" autocorrect="off" spellcheck="false" maxlength="10" onfocus="selectPhysicalTripValue(this)" onclick="selectPhysicalTripValue(this)" oninput="physicalTripChanged()" aria-describedby="physicalTripHelp"><span class="physical-input-unit">km</span></div>
    <p id="physicalTripHelp" class="physical-help">Lees de kilometerstand van je auto af.</p>
    <p id="physicalTripDistance" class="physical-distance" aria-live="polite"></p>
    <input id="physicalTripConfirmed" type="checkbox" hidden>
    <button id="physicalConfirmButton" class="physical-primary" type="button" onclick="confirmPhysicalTripStep()">✓ Startstand bevestigen</button>
    <details class="gps-details" id="physicalGpsDetails"><summary>GPS-informatie bekijken</summary><div class="physical-facts"><div><small>GPS gemeten</small><b id="physicalGps">—</b></div><div><small>GPS-voorstel</small><b id="physicalProposal">—</b></div></div><p class="physical-warning" id="physicalGpsWarning" role="status"></p></details>
  </section>
  <div id="tripStartFields"><div class="tax-note">Start hier een zakelijke ritregistratie. De fysieke tellerstand blijft leidend.</div><div class="purpose-grid"><div class="field"><label>Doel / afspraak</label><input id="tripPurpose" maxlength="120" placeholder="Bijv. klantbezoek"></div><div class="field"><label>Klant / project</label><input id="tripClient" maxlength="120" placeholder="Optioneel"></div></div><div class="field"><label>Ritnotitie (optioneel)</label><input id="tripTripNote" maxlength="250" placeholder="Bijv. offertebespreking"></div></div>
  <input id="tripOdo" type="hidden"><div class="guide-section active" id="tripStepOdo"><div class="guide-head"><span class="step-badge">1</span><b>Kilometerstand</b><small id="tripOdoStepHint">Laatste stand is vooringesteld</small></div><div class="odo-suggest" id="tripOdoSuggestion"><div class="odo-suggest-label">Berekende kilometerstand</div><div class="odo-suggest-value"><b id="tripOdoSuggestedValue">—</b> <span>km</span></div><div class="odo-suggest-detail" id="tripOdoSuggestedDetail"></div><div class="odo-suggest-actions"><button class="odo-suggest-accept" type="button" onclick="acceptTripOdoSuggestion()">✓ Akkoord</button><button class="odo-suggest-edit" type="button" onclick="editTripOdoSuggestion()">Wijzigen</button></div></div><div class="odo-editor" id="tripOdoEditor"><div class="odo-wheelbox" id="tripOdoWheels"></div><div class="odo-live"><b id="tripOdoDisplay">—</b><span>km</span></div><div class="odo-last" id="tripOdoLast"></div><label class="assistant-note"><input type="checkbox" id="tripOdoChecked"> Ik heb de vorige én huidige tellerstand gecontroleerd; gebruik dit traject voor kilometerleren.</label><button class="guide-next" type="button" onclick="guideTo('tripStepLocation')">Kilometerstand bevestigen →</button></div></div>
  <div class="guide-section" id="tripStepLocation" hidden><div class="guide-head"><span class="step-badge">2</span><b>📍 Locatie vastleggen</b><small>Kies een snelknop of zoek een adres</small></div><div class="field" style="margin-top:0"><label>Datum & tijd</label><input id="tripDate" type="datetime-local"></div><div class="trip-location-box"><b id="tripLocationTitle">📍 Nog geen locatie vastgelegd</b><small id="tripLocationDetail">Kies hieronder de juiste locatie.</small><div class="trip-location-actions"><button id="tripHomeButton" class="location-big" type="button" onclick="selectTripHome()">🏠 Thuis</button><button id="tripSchoolButton" class="location-big" type="button" onclick="selectTripSchool()">🏫 School</button><button id="tripCurrentLocationButton" class="location-big location-current" type="button" onclick="captureTripLocation()">📍 Gebruik huidige locatie</button></div><div id="tripAddressChoices" class="address-choices"></div><div id="tripHouseSearchBox" hidden><div class="field"><label id="tripHouseLabel" for="tripHouseNumber">Huisnummer zoeken in de herkende straat</label><input id="tripHouseNumber" type="text" inputmode="text" autocomplete="off" maxlength="22" placeholder="Bijv. 7 of 7a"></div><div id="tripHouseStatus" role="status" aria-live="polite"></div><div id="tripHouseResults" class="address-choices"></div></div><button id="tripOtherAddressButton" type="button" class="linkbtn" onclick="enableTripManualSearch()">Andere straat of plaats zoeken</button><div id="tripManualBox" class="field" hidden><label for="tripManualAddress">Ander adres zoeken</label><input id="tripManualAddress" maxlength="120" placeholder="Straat, huisnummer en plaats"></div><div class="google-attrib" id="tripGoogleAttrib" style="display:none">Adres via <b translate="no">Google Maps</b></div></div></div>
  <div class="field"><label>Notitie bij deze stop (optioneel)</label><input id="tripStopNote" maxlength="250" placeholder="Bijv. bezoek afgerond"></div><div id="tripFinishFields" style="display:none"><div class="field"><label>Afwijkende route (alleen indien van toepassing)</label><input id="tripDeviatingRoute" maxlength="300" placeholder="Bijv. omleiding via A1 wegens afsluiting"></div></div>
  <button class="trip-save-sticky" id="tripSaveButton" onclick="saveTripPoint()">Opslaan</button>
</div></div>

<div class="modal" id="distanceModal" role="dialog" aria-modal="true" aria-labelledby="distanceTitle"><div class="sheet"><div class="sheethead"><h2 id="distanceTitle">⚠️ Tellerstand controleren</h2><button class="close" aria-label="Terug" onclick="cancelPhysicalCheck()">✕</button></div><p id="distanceExplanation" class="physical-warning"></p><div class="physical-facts" id="distanceFacts"></div><p class="assistant-note">De fysieke kilometerstand blijft leidend. GPS is uitsluitend een controle en overschrijft je bevestigde tellerstand niet.</p><p id="distanceError" class="physical-warning" role="status"></p><div class="physical-actions"><button class="odo-suggest-edit" id="distanceBack" onclick="cancelPhysicalCheck()">Terug en controleren</button><button class="save" id="distanceConfirm" onclick="confirmPhysicalCheck()">Na controle verder</button></div></div></div>

<div class="modal" id="tripSuccessModal" role="dialog" aria-modal="true" aria-labelledby="tripSuccessTitle"><div class="sheet trip-sheet"><div class="trip-success-card"><div class="trip-success-check">✓</div><h2 id="tripSuccessTitle">Rit vastgelegd!</h2><div class="trip-success-grid"><div><small>Startlocatie</small><b id="tripSuccessStartLocation">—</b></div><div><small>Eindlocatie</small><b id="tripSuccessEndLocation">—</b></div><div><small>Startstand</small><b id="tripSuccessStartOdo">—</b></div><div><small>Eindstand</small><b id="tripSuccessEndOdo">—</b></div><div class="trip-success-distance"><small>Definitieve afstand</small><b id="tripSuccessDistance">—</b></div><div><small>Datum en tijd</small><b id="tripSuccessDate">—</b></div></div><div class="trip-success-actions"><button class="save" onclick="newTripFromSuccess()">Nieuwe rit registreren</button><button class="linkbtn" onclick="overviewFromSuccess()">Naar overzicht</button></div></div></div></div>

<div class="modal" id="tripEditModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>✏️ Rit corrigeren</h2><button class="close" onclick="closeModal('tripEditModal')">✕</button></div>
  <input id="editTripId" type="hidden"><div class="field"><label>Hele rit<select id="editType"><option value="">Indeling behouden</option><option value="business">Zakelijk</option><option value="private">Privé</option></select></label></div><div id="editTripStops"></div><div class="field"><label>Doel / afspraak</label><input id="editTripPurpose" maxlength="120"></div><div class="field"><label>Klant / project</label><input id="editTripClient" maxlength="120"></div><div class="field"><label>Afwijkende route</label><input id="editTripRoute" maxlength="300" placeholder="Alleen invullen indien van toepassing"></div><div class="field"><label>Toelichting</label><input id="editTripNote" maxlength="250"></div><div class="tax-note">Een correctie wordt vastgelegd in het wijzigingslogboek.</div><p role="status" id="editPreview"></p><button id="editTripSave" class="save" onclick="saveTripEdit()">Correctie opslaan</button>
</div></div>

<div class="modal" id="oilHistoryModal" role="dialog" aria-modal="true" aria-labelledby="oilHistoryTitle"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2 id="oilHistoryTitle">🛢️ Oliebeurt</h2><button type="button" class="close" onclick="closeModal('oilHistoryModal')" aria-label="Sluiten">✕</button></div><form id="oilHistoryForm" onsubmit="saveOilEntry(event)"><input id="oilHistoryId" type="hidden"><div class="field"><label for="oilHistoryKind">Soort onderhoud</label><select id="oilHistoryKind" required><option value="top_up">Olie bijvullen</option><option value="change">Olie verversen</option></select></div><div class="field"><label for="oilHistoryDate">Datum</label><input id="oilHistoryDate" type="date" required></div><div class="field"><label for="oilHistoryType">Olietype / specificatie</label><input id="oilHistoryType" list="oilTypes" maxlength="120" placeholder="Bijv. 0W-20" required><datalist id="oilTypes"><option value="0W-20"><option value="5W-30"><option value="5W-40"><option value="10W-40"></datalist></div><div class="field"><label for="oilHistoryAmount">Hoeveelheid (ml)</label><input id="oilHistoryAmount" type="number" inputmode="numeric" min="1" max="20000" step="1" placeholder="Bijv. 300" required></div><div class="field"><label for="oilHistoryOdometer">Tellerstand bij onderhoud (km)</label><input id="oilHistoryOdometer" type="number" inputmode="numeric" min="0" max="999999" step="1" required><small>Alleen voor je onderhoudshistorie; past de huidige teller niet aan.</small></div><div class="field"><label for="oilHistoryNote">Opmerking (optioneel)</label><textarea id="oilHistoryNote" maxlength="1000" rows="3" placeholder="Bijv. thuis bijgevuld"></textarea></div><p id="oilHistoryError" role="alert"></p><button type="submit" class="save" id="oilHistorySave">Oliebeurt opslaan</button></form></div></div>

<div class="modal" id="knownPlacesModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>📌 Bekende plekken</h2><button class="close" onclick="closeModal('knownPlacesModal')">✕</button></div>
  <div class="tax-note">Voorbeeld: <b>School</b> → aankomst Privé, vertrek naar onbekende bestemming → Zakelijk. Dan wordt Thuis → School als privé voorgesteld en School → Groningen als zakelijk. Met de automatische ritassistent wordt voor iedere bekende plek ook een <b>passieve Home Assistant-zone</b> bijgehouden, zodat je iPhone bij aankomst sneller een locatie-update kan sturen.</div>
  <div class="known-list" id="knownPlacesList"></div>
  <button class="location-big" type="button" onclick="newKnownPlace()">＋ Nieuwe bekende plek</button>
</div></div>

<div class="modal" id="knownPlaceEditModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2 id="knownEditTitle">📌 Bekende plek</h2><button class="close" onclick="closeModal('knownPlaceEditModal')">✕</button></div>
  <input id="knownId" type="hidden"><input id="knownLat" type="hidden"><input id="knownLon" type="hidden">
  <div class="field"><label>Naam</label><input id="knownName" maxlength="80" placeholder="Bijv. Thuis, School, Kantoor"></div>
  <div class="field"><label>Soort plek</label><select id="knownCategory"><option value="home">🏠 Thuis</option><option value="school">🏫 School</option><option value="work">🏢 Werk</option><option value="client">🤝 Klant</option><option value="family">👨‍👩‍👧 Familie</option><option value="private">❤️ Privé</option><option value="other">📍 Overig</option></select></div>
  <div class="field"><label>Als ik hier aankom, voorstel</label><select id="knownArrival"><option value="ask">❓ Altijd vragen</option><option value="private">🏠 Privé</option><option value="business">💼 Zakelijk</option></select></div>
  <div class="field"><label>Vanaf hier naar een onbekende plek</label><select id="knownDepart"><option value="ask">❓ Geen vaste suggestie</option><option value="private">🏠 Stel Privé voor</option><option value="business">💼 Stel Zakelijk voor</option></select></div>
  <div class="field"><label>Herkenningsradius</label><div class="place-radius"><input id="knownRadius" type="range" min="50" max="600" step="10" value="180" oninput="$('knownRadiusVal').textContent=this.value+' m'"><b id="knownRadiusVal">180 m</b></div></div>
  <div class="field"><label>Locatie</label><div class="place-preview" id="knownAddressPreview"></div><button class="location-big" type="button" onclick="useKnownPlaceCurrentLocation()">📍 Gebruik huidige locatie</button><div class="place-preview" id="knownCoord">Locatie nog niet vastgelegd</div><div class="known-list" id="knownAddressChoices"></div><button class="guide-next" type="button" onclick="showKnownPlaceAddressSearch()">🔎 Ander adres zoeken</button><div id="knownAddressSearch" hidden><div class="field"><label for="knownAddressQuery">Straat, huisnummer en plaats</label><input id="knownAddressQuery" maxlength="200" placeholder="Straat, huisnummer en plaats" onkeydown="if(event.key==='Enter')searchKnownPlaceAddress()"></div><div class="assistant-actions"><button class="odo-suggest-edit" type="button" onclick="searchKnownPlaceAddress()">🔎 Zoeken</button></div><div class="known-list" id="knownAddressResults"></div></div><button class="guide-next" id="knownGpsOnly" type="button" hidden onclick="useKnownPlaceGpsOnly()">📍 Alleen huidige GPS-positie gebruiken</button></div>
  <button class="save" onclick="saveKnownPlace()">Bekende plek opslaan</button>
</div></div>

<div class="modal" id="stopPromptModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>Actieve rit opslaan?</h2><button class="close" onclick="closeModal('stopPromptModal')">✕</button></div><p id="stopPromptAddress"></p><p>Je lijkt stil te staan. Wil je de tellerstand controleren en je rit afsluiten?</p><button class="save" onclick="finishFromStopPrompt()">Ja, rit controleren en opslaan</button><button class="guide-next" onclick="closeModal('stopPromptModal')">Nee, ik rijd verder</button></div></div>
<div class="modal" id="assistantModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>📍 Je bent aangekomen</h2><button class="close" onclick="closeModal('assistantModal')">✕</button></div>
  <input id="assistantId" type="hidden"><input id="assistantOdo" type="hidden">
  <div class="assistant-route-big" id="assistantRoute">—</div>
  <div class="assistant-note" id="assistantReason"></div>
  <div class="guide-section" id="assistantRouteSection">
   <div class="guide-head"><span class="step-badge">1</span><b>ROUTE</b><small>Adrescontrole</small></div>
   <div class="assistant-note"><b>VERTREK</b><br><span id="addrCurrentOrigin">—</span><br><br><b>AANKOMST</b><br><span id="addrCurrentLabel">—</span></div>
   <div class="assistant-actions"><button class="edit-address" type="button" onclick="chooseAssistantRouteSide('origin')">✏️ Vertrekadres aanpassen</button><button class="edit-address" type="button" onclick="chooseAssistantRouteSide('destination')">✏️ Aankomstadres aanpassen</button></div>
   <div class="field"><label id="addrQueryLabel">Zoek adres</label><input id="addrQuery" placeholder="Straat, huisnummer, plaats" onkeydown="if(event.key==='Enter')searchAssistantAddress()"></div>
   <div class="assistant-actions"><button class="odo-suggest-edit" type="button" onclick="searchAssistantAddress()">🔍 Zoeken</button></div>
   <div class="known-list" id="addrResults"></div>
   <div class="odo-suggest" id="addrPreview">
    <div class="odo-suggest-label">Effectief vertrek</div>
    <div class="assistant-route-big" id="addrPreviewOrigin" style="font-size:14px">—</div>
    <div class="odo-suggest-label" style="margin-top:8px">Effectieve aankomst</div>
    <div class="assistant-route-big" id="addrPreviewLabel" style="font-size:15px">—</div>
    <div class="odo-suggest-detail" id="addrPreviewDetail"></div>
    <div class="odo-suggest-label" style="margin-top:8px">Afstand</div>
    <div class="odo-suggest-detail" id="addrPreviewDistance">—</div>
    <div class="odo-suggest-label" style="margin-top:8px" id="addrPreviewOdoLabel">Voorgestelde eindstand</div>
    <div class="odo-suggest-detail" id="addrPreviewOdo">—</div>
    <button class="save" type="button" id="addrUseBtn" onclick="useAssistantAddressResult()" disabled>✓ Gebruik dit adres</button>
   </div>
  </div>
  <div class="odo-suggest show" id="arrivalProposal" aria-live="polite"><div class="odo-suggest-label">Voorgestelde tellerstand</div><div class="odo-suggest-value"><b id="arrivalOdoValue">—</b> <span>km</span></div><div class="odo-suggest-detail" id="arrivalOdoDetail"></div><button class="odo-suggest-edit" type="button" onclick="editArrivalProposal()">Aanpassen</button></div>
  <div class="field"><label>Ritsoort</label><div class="segment-choice"><button type="button" id="assistantBusiness" class="business" onclick="setAssistantType('business')">💼 Zakelijk</button></div></div>
  <div class="odo-editor" id="arrivalEditor"><div class="field"><label>Kilometerstand bij vertrek</label><input id="assistantStartOdo" type="number" inputmode="numeric" min="0" step="1"><div style="font-size:10px;color:var(--muted);margin-top:5px">Wordt vooringevuld met de laatst bekende stand. Controleer deze vóór opslaan.</div></div>
  <div class="guide-section active" id="assistantStepOdo"><div class="guide-head"><span class="step-badge">2</span><b>Kilometerstand bij aankomst</b><small>Scroll de cijfers</small></div><div class="odo-wheelbox" id="assistantOdoWheels"></div><div class="odo-live"><b id="assistantOdoDisplay">—</b><span>km</span></div><div class="odo-last" id="assistantOdoLast"></div></div>
  <label class="assistant-note"><input type="checkbox" id="arrivalOdoChecked"> Ik heb de vertrek- én aankomststand op de echte teller gecontroleerd. Gebruik dit traject voor kilometerleren.</label></div>
  <label class="assistant-note" id="arrivalFinishWrap"><input type="checkbox" id="arrivalFinish"> Ook mijn actieve ritregistratie afsluiten</label>
  <section class="physical-card"><label for="assistantPhysicalValue">Werkelijke tellerstand</label><input id="assistantPhysicalValue" type="text" inputmode="numeric" maxlength="10" autocomplete="off" oninput="$('assistantPhysicalConfirmed').checked=false;cancelPhysicalCheck()"><p class="assistant-note">Controleer de fysieke vertrek- én aankomstteller. GPS en routeberekeningen zijn uitsluitend voorstellen.</p><label class="physical-consent"><input id="assistantPhysicalConfirmed" type="checkbox">Ik heb beide fysieke tellerstanden gecontroleerd.</label></section>
  <button class="save" id="arrivalSave" onclick="saveAssistantArrival()">Gecontroleerde aankomst opslaan</button>
</div></div>

<div class="modal" id="settingsModal"><div class="sheet"><div class="grab"></div><div class="sheethead"><h2>⚙️ Instellingen</h2><button class="close" onclick="closeModal('settingsModal')">✕</button></div>
  <div class="field"><label>Naam auto</label><input id="setVehicle"></div><div class="field"><label>Brandstof</label><input id="setFuel"></div><div class="field"><label for="setTankCapacity">Tankinhoud (liter)</label><input id="setTankCapacity" inputmode="decimal" placeholder="Onbekend" aria-describedby="capacityHint"><small id="capacityHint">Gebruik de inhoud uit je voertuighandleiding voor de brandstofschatting.</small></div><div class="field"><label>Valuta</label><input id="setCurrency" maxlength="3"></div>
  <div class="field"><label for="setKmRate">Zakelijke kilometervergoeding</label><div style="display:flex;align-items:center;gap:8px"><span>€</span><input id="setKmRate" type="text" inputmode="decimal" aria-describedby="setKmRateHelp"><span style="white-space:nowrap">per km</span></div><small id="setKmRateHelp">Dit bedrag wordt gebruikt voor de zakelijke kilometerdeclaratie.</small></div>
  <div class="field"><label>Bestuurder (voor ritten-PDF)</label><input id="setDriver" maxlength="80" placeholder="Naam bestuurder"></div>
  <div class="field"><label>Bedrijf (voor ritten-PDF)</label><input id="setCompany" maxlength="80" placeholder="Bedrijfsnaam"></div>
  <div class="field"><label>Merk auto</label><input id="setMake" maxlength="80" placeholder="Bijv. Volkswagen"></div>
  <div class="field"><label>Type / model</label><input id="setModel" maxlength="80" placeholder="Bijv. Golf Variant"></div>
  <div class="field"><label>Kenteken</label><input id="setPlate" maxlength="20" placeholder="Bijv. AB-12-CD"></div><div class="row2"><div class="field"><label>Auto beschikbaar vanaf</label><input id="setPeriodFrom" type="date"></div><div class="field"><label>Auto beschikbaar t/m</label><input id="setPeriodTo" type="date"></div></div>
  <div class="field"><label>Locatie-fallback (blijvend opgeslagen)</label><select id="setLocationEntity"><option value="">Geen — alleen GPS van browser</option></select><div style="font-size:11px;color:var(--muted);margin-top:5px">Als iOS/Ingress geen browser-GPS toestaat, gebruikt 📍 deze Home Assistant person/device_tracker.</div></div>
  <div class="assistant-settings">
    <h3>🤖 Automatische ritassistent</h3>
    <p>Herkent bekende plekken op de achtergrond, maakt passieve Home Assistant-zones en stuurt een melding om een zakelijke rit te bevestigen zodra een aankomst wordt gedetecteerd.</p>
    <div class="toggle"><div><b>Ritassistent actief</b><div style="font-size:10px;color:var(--muted)">Volgt de gekozen tracker ook als deze app niet open staat.</div></div><label class="switch"><input id="setAssistantEnabled" type="checkbox"><span class="slider"></span></label></div>
    <div class="toggle"><div><b>Persoonlijke kilometercorrectie</b><div class="assistant-note" id="calibrationStatus"></div><div class="assistant-note">Leert alleen van expliciet gecontroleerde tellerstanden. Minimaal 5 stabiele trajecten; maximaal 10% correctie. Uitzetten behoudt je historie.</div></div><label class="switch"><input id="setDistanceLearning" type="checkbox"><span class="slider"></span></label></div>
    <div class="field"><label>Persoon / iPhone voor achtergrondlocatie</label><select id="setAssistantLocation"><option value="">Kies tracker</option></select></div>
    <div class="field"><label>Mobiele meldingsservice</label><select id="setAssistantNotify"><option value="">Kies iPhone-melding</option></select></div>
    <div class="toggle"><div><b>Bekende plekken als HA-zones</b><div style="font-size:10px;color:var(--muted)">Passieve zones geven de Companion-app snellere geofence-updates.</div></div><label class="switch"><input id="setAssistantSyncZones" type="checkbox"><span class="slider"></span></label></div>
    <div class="toggle"><div><b>Onbekende stops herkennen</b><div style="font-size:10px;color:var(--muted)">Experimenteel: probeert ook een stop zoals Groningen te herkennen.</div></div><label class="switch"><input id="setAssistantUnknown" type="checkbox"><span class="slider"></span></label></div>
    <div class="row2"><div class="field"><label>Snelle stopmelding na (sec)</label><input id="setAssistantFastStop" type="number" min="20" max="180" step="5"><div style="font-size:10px;color:var(--muted);margin-top:5px">Groningen en Drenthe: ingestelde tijd. Overijssel: altijd 10 seconden.</div></div><div class="field"><label>Minimale ritafstand (m)</label><input id="setAssistantMinTrip" type="number" min="100" max="10000" step="100"></div></div>
    <div class="field"><label>Onbekende stop fallback (min)</label><input id="setAssistantStopMin" type="number" min="2" max="30" step="1"><div style="font-size:10px;color:var(--muted);margin-top:5px">Blijft gebruikt voor algemene ritassistent-herkenning; de snelle push is apart en provinciegebonden.</div></div>
    <div class="settings-actions"><button class="linkbtn" style="font:inherit" onclick="testAssistantNotification()">🔔 Test melding</button><button class="linkbtn" style="font:inherit" onclick="syncAssistantZones()">📍 Zones synchroniseren</button></div>
  </div>
  <div class="field" id="initialWrap"><label>Begin-kilometerstand</label><input id="setInitial" type="number" inputmode="decimal" step="0.1"><div style="font-size:11px;color:var(--muted);margin-top:5px">Alleen van toepassing als er nog geen registraties zijn.</div></div>
  <div class="pwa-card" id="dailyCard" style="display:grid;gap:9px;grid-template-columns:minmax(0,1fr)">
    <b>☁️ Rittenadministratie · Google Drive</b>
    <strong id="dailyStatus" style="font-size:14px"></strong>
    <small id="dailyLast"></small><small id="dailyNext"></small>
    <small>Alle afgeronde ritten, ook privé, als leesbare CSV en PDF. Dagen zonder ritten worden overgeslagen.</small>
    <button class="pwa-install" style="background:#bf2435;color:white;border-color:#ef6471" type="button" id="dailyToday" onclick="runDaily('today')">Nu CSV + PDF opslaan</button>
    <a class="pwa-install" style="text-align:center;text-decoration:none" id="dailyFolder" target="_blank" rel="noopener noreferrer">📁 Google Drive-map openen</a>
    <button class="pwa-install" type="button" id="dailyMissing" onclick="runDaily('missing')">🕒 Ontbrekende dagen alsnog opslaan</button>
    <small role="status" id="dailyResult"></small>
  </div>

  <div class="pwa-card"><b>☁️ Versleutelde Google Drive-back-up</b><small id="backupStatusText">Configureer Google Drive in de add-onconfiguratie. Stel backup_retention_days in op 0 om back-ups onbeperkt te bewaren.</small><div class="settings-actions"><button class="pwa-install" type="button" onclick="runBackupNow()">Nu back-up maken</button></div></div>
  <div class="pwa-card"><b>📲 Zelfstandige iPhone-app</b><small id="pwaInstallText">Installeer Rit & Tank op je beginscherm voor een eigen icoon, fullscreen weergave en een offline beschikbare app-interface.</small><div class="settings-actions"><button class="pwa-install" id="pwaInstallButton" type="button" onclick="installPwa()">Zet op beginscherm</button><button class="linkbtn" id="standaloneLogoutButton" style="display:none;font:inherit" type="button" onclick="logoutStandalone()">Uitloggen</button></div></div>
  <div class="tech" id="techStatus"></div>
  <section class="assistant-panel show">
    <b>Diagnoselog voor ondersteuning</b>
    <p>Laatste 500 gebeurtenissen, maximaal 48 uur. Zonder adressen, exacte GPS-coördinaten of sleutels. Registratie begint na deze update.</p>
    <button type="button" class="btn" onclick="loadDiagnosticLog()">Log ophalen / vernieuwen</button>
    <p id="diagnosticStatus" role="status">Haal na je test de nieuwste log op.</p>
    <textarea id="diagnosticText" readonly rows="7" aria-label="Diagnoselog" style="width:100%;box-sizing:border-box" placeholder="Je diagnoselog verschijnt hier"></textarea>
    <div class="action-row">
      <button type="button" class="btn" onclick="copyDiagnosticLog()">Kopieer log</button>
      <button type="button" class="btn" onclick="downloadDiagnosticLog()">Download log</button>
    </div>
  </section>
  <section class="assistant-settings" aria-labelledby="administrationTitle">
    <h3 id="administrationTitle">Administratie</h3>
    <p>Verwijder alle rit- en testgegevens en begin met een schone administratie. Instellingen en configuratie blijven behouden.</p>
    <p id="administrationStatus"></p>
    <button type="button" class="linkbtn" onclick="openAdministrationReset()">Nieuwe administratie starten</button>
  </section>
  <button class="save" onclick="saveSettings()">Instellingen opslaan</button><div class="settings-actions"><a class="linkbtn" href="api/export.csv">⬇️ Tank/auto CSV</a><a class="linkbtn" id="settingsBusinessCsv" onclick="openPdfSelector(event,'csv')" href="api/business.csv">🧾 Ritten CSV</a><a class="linkbtn" id="settingsBusinessPdf" onclick="openPdfSelector(event)" href="api/business.pdf?period=month">📄 Fiscale PDF</a><button class="linkbtn" style="font:inherit" onclick="reloadData()">↻ Vernieuwen</button></div>
</div></div>

<div class="modal" id="administrationResetModal" role="dialog" aria-modal="true" aria-labelledby="resetTitle"><div class="sheet">
  <div class="sheethead"><h2 id="resetTitle">Nieuwe administratie starten</h2><button type="button" class="close" aria-label="Annuleren" onclick="cancelAdministrationReset()">✕</button></div>
  <p>Dit verwijdert permanent alle ritten en administratieve testgegevens. Dit kan niet ongedaan worden gemaakt.</p>
  <p>Ook tankbeurten, tankbonnen, olie-onderhoudshistorie, correcties en aangeleerde ritgegevens verdwijnen uit de administratie. Instellingen en bekende locaties blijven behouden.</p>
  <p>Vóór het wissen wordt een private lokale herstelback-up gemaakt. Deze bevat de oude gegevens en is niet via de app beschikbaar. Eerder gedownloade bestanden en Google Drive-archieven blijven bestaan.</p>
  <div class="field"><label for="resetConfirmation">Typ exact RESET</label><input id="resetConfirmation" autocomplete="off" autocapitalize="characters" spellcheck="false" oninput="updateAdministrationReset()"></div>
  <div id="resetOdometerStep" hidden>
    <div class="field"><label for="resetOdometer">Wat is de huidige kilometerstand van de auto?</label><input id="resetOdometer" type="text" inputmode="decimal" placeholder="Bijvoorbeeld 64.603" aria-describedby="resetOdometerHelp" oninput="updateAdministrationReset()"><small id="resetOdometerHelp">Vul de echte tellerstand in hele kilometers in (0 t/m 999.999 km). Punten scheiden duizendtallen. Gereden sinds start administratie begint op 0 km.</small></div>
    <p id="resetBaselinePreview" role="status"></p>
  </div>
  <p id="resetError" role="alert"></p>
  <button type="button" class="save" id="resetFinalButton" style="background:#a32121" disabled onclick="submitAdministrationReset()">Administratie definitief wissen</button>
  <button type="button" class="linkbtn" onclick="cancelAdministrationReset()">Annuleren</button>
</div></div>

<script>
let DATA=null, PERIOD='month', METRIC='km', VIEW='auto', FUEL_LOCATION=null, FUEL_PLACE=null, PLACE_RESULTS=[], TRIP_LOCATION=null, TRIP_MODE='start', TRIP_SEGMENT_TYPE='business', TRIP_ODO_MANUAL=false, KNOWN_EDIT_LOCATION=null, ASSISTANT_ITEM=null, ASSISTANT_TYPE='';
let DEFERRED_INSTALL_PROMPT=null, LAUNCH_ACTION_DONE=false, PWA_WORKER_READY=false;
const $=id=>document.getElementById(id);
function api(path,opts={}){return fetch(path,{cache:'no-store',credentials:'same-origin',...opts}).then(async r=>{let d=await r.json().catch(()=>({error:'Onbekende fout'}));if(r.status===401){setTimeout(()=>location.reload(),150);throw new Error('Je sessie is verlopen. Log opnieuw in.')}if(!r.ok){let e=new Error(d.error||'Fout');e.code=d.code;e.conflicts=d.conflicts;e.confirmation_key=d.confirmation_key;throw e}return d})}
function isStandalone(){return window.matchMedia('(display-mode: standalone)').matches||window.navigator.standalone===true}
function isIos(){return /iphone|ipad|ipod/i.test(navigator.userAgent)}
function updateOnlineState(){let banner=$('offlineBanner');if(banner)banner.classList.toggle('show',!navigator.onLine)}
function updatePwaInstallUi(){let button=$('pwaInstallButton'),text=$('pwaInstallText');if(!button||!text)return;if(isStandalone()){button.textContent='✓ App is geïnstalleerd';button.disabled=true;text.textContent='Rit & Tank draait als zelfstandige app vanaf je beginscherm.';return}button.disabled=false;button.textContent=DEFERRED_INSTALL_PROMPT?'App installeren':'Zet op beginscherm';text.textContent=isIos()?'Open deze pagina in Safari en kies Deel → Zet op beginscherm. De app opent daarna fullscreen met een eigen icoon.':'Installeer Rit & Tank voor een eigen icoon, appvenster en offline beschikbare interface.'}
async function installPwa(){if(isStandalone()){toast('Rit & Tank is al als app geopend');return}if(DEFERRED_INSTALL_PROMPT){DEFERRED_INSTALL_PROMPT.prompt();let choice=await DEFERRED_INSTALL_PROMPT.userChoice;DEFERRED_INSTALL_PROMPT=null;updatePwaInstallUi();toast(choice.outcome==='accepted'?'App wordt geïnstalleerd':'Installatie geannuleerd');return}if(isIos()){alert('Zo installeer je Rit & Tank op je iPhone:\n\n1. Open deze pagina in Safari.\n2. Tik op Deel (vierkant met pijl omhoog).\n3. Kies “Zet op beginscherm”.\n4. Tik op “Voeg toe”.\n\nOpen daarna het Rit & Tank-icoon vanaf je beginscherm.');return}alert('Open het browsermenu en kies “App installeren” of “Toevoegen aan startscherm”.')}
async function initPwa(){updateOnlineState();updatePwaInstallUi();window.addEventListener('online',()=>{updateOnlineState();toast('Verbinding hersteld');reloadData()});window.addEventListener('offline',()=>{updateOnlineState();toast('Je bent offline',true)});window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();DEFERRED_INSTALL_PROMPT=e;updatePwaInstallUi()});window.addEventListener('appinstalled',()=>{DEFERRED_INSTALL_PROMPT=null;updatePwaInstallUi();toast('Rit & Tank is geïnstalleerd')});if(!('serviceWorker' in navigator))return;let secure=location.protocol==='https:'||['localhost','127.0.0.1'].includes(location.hostname);if(!secure)return;try{await navigator.serviceWorker.register('service-worker.js');await navigator.serviceWorker.ready;PWA_WORKER_READY=true}catch(e){console.warn('PWA-serviceworker niet beschikbaar',e)}}
async function loadAuthStatus(){try{let r=await fetch('api/auth/status',{cache:'no-store',credentials:'same-origin'}).then(x=>x.json());let b=$('standaloneLogoutButton');if(b)b.style.display=r.mode==='standalone'&&r.authorized?'inline-flex':'none'}catch(e){}}
async function logoutStandalone(){if(!confirm('Uitloggen uit de zelfstandige Rit & Tank-app?'))return;try{await fetch('api/auth/logout',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json'},body:'{}'});location.reload()}catch(e){toast('Uitloggen mislukt',true)}}
function handleLaunchAction(){if(LAUNCH_ACTION_DONE||!DATA)return;LAUNCH_ACTION_DONE=true;let action=new URLSearchParams(location.search).get('open');if(action==='fuel')setTimeout(()=>openFuel(),100);if(action==='trip')setTimeout(()=>{switchView('business');openTripPoint('start')},100)}
function fmt(n,d=1){if(n===null||n===undefined||Number.isNaN(Number(n)))return '—';return Number(n).toLocaleString('nl-NL',{minimumFractionDigits:d,maximumFractionDigits:d})}
function money(n){let c=DATA?.settings?.currency||'€';return n===null||n===undefined?'—':`${c} ${fmt(n,2)}`}
// km / liters equals 100 / unrounded (liters / km * 100); never invert displayed rounded l100.
function kmPerLiter(f){const km=Number(f?.km),liters=Number(f?.liters);return f?.l100==null||!Number.isFinite(km)||!Number.isFinite(liters)||km<=0||liters<=0?'—':`1 : ${fmt(km/liters,1)}`}
function localInputNow(){let d=new Date();d.setMinutes(d.getMinutes()-d.getTimezoneOffset());return d.toISOString().slice(0,16)}
function toast(msg,error=false){let t=$('toast');t.textContent=msg;t.className='toast show'+(error?' error':'');setTimeout(()=>t.className='toast',3300)}
let modalScrollY=0;function lockModalScroll(){if(document.body.classList.contains('modal-open'))return;modalScrollY=window.scrollY;document.body.style.top=`-${modalScrollY}px`;document.body.classList.add('modal-open')}function unlockModalScroll(){if(document.querySelector('.modal.show'))return;let scrollY=modalScrollY;document.body.classList.remove('modal-open');document.body.style.top='';modalScrollY=0;window.scrollTo(0,scrollY)}function closeModal(id){if(id==='fuelModal'){if(fuelDraft?.saving)return;resetFuelPhoto()}if(id==='tripModal'){clearTimeout(TRIP_HOUSE_TIMER);++TRIP_HOUSE_REQUEST;++TRIP_ADDRESS_REQUEST;++TRIP_ROUTE_PREVIEW_REQUEST;TRIP_STREET_CONTEXT='';}if(id==='assistantModal')openAssistantComplete.request=(openAssistantComplete.request||0)+1;if(['tripModal','assistantModal','distanceModal'].includes(id)){PHYSICAL_PENDING=null;++PHYSICAL_GENERATION;}$(id).classList.remove('show');unlockModalScroll()} function openModal(id){lockModalScroll();$(id).classList.add('show');let sh=$(id).querySelector('.sheet');if(sh)sh.scrollTop=0}
let GUIDE_TIMER=null;
function guideTo(id,delay=80){clearTimeout(GUIDE_TIMER);GUIDE_TIMER=setTimeout(()=>{let el=$(id);if(!el)return;let modal=el.closest('.modal');if(modal&&!modal.classList.contains('show'))return;if(modal)modal.querySelectorAll('.guide-section').forEach(x=>x.classList.toggle('active',x===el));let sheet=el.closest('.sheet');if(sheet){let top=el.getBoundingClientRect().top-sheet.getBoundingClientRect().top+sheet.scrollTop-24;sheet.scrollTo({top:Math.max(0,top),behavior:'smooth'})}else el.scrollIntoView({behavior:'smooth',block:'center'})},delay)}
let FINANCE_MONTH = null;
async function reloadData(){
  try{
    DATA=await api(`api/summary?period=${PERIOD}${FINANCE_MONTH?'&finance_month='+encodeURIComponent(FINANCE_MONTH):''}`);
    FINANCE_MONTH=DATA.finance_navigation?.selected_month||null;
    await migrateLocationFallback();render();handleLaunchAction()
  }catch(e){toast(e.message,true)}
}
function stepFinanceMonth(direction){
  const n=DATA?.finance_navigation;
  if(!n || (direction<0&&!n.has_previous) || (direction>0&&!n.has_next))return;
  const [y,m]=n.selected_month.split('-').map(Number);
  const d=new Date(Date.UTC(y,m-1+direction,1));
  FINANCE_MONTH=d.toISOString().slice(0,7);
  reloadData();
}
function setVehicleGauge(id, percent, tone) {
  const track = $(id);
  track.dataset.tone = tone;
  track.firstElementChild.style.width = (percent == null ? 0 : Math.max(0, Math.min(100, percent))) + '%';
}
async function editCapacity(){
  await openSettings();
  $('setTankCapacity').scrollIntoView({block:'center'});
  $('setTankCapacity').focus();
}
function renderVehicleDashboard() {
  const fuel = DATA.fuel_estimate;
  const oil = DATA.oil_insight || {};
  const year = DATA.annual_finance || {};
  const unknown = 'Onvoldoende gegevens voor schatting';
  $('tankEstimate').textContent = fuel ? '± ' + fmt(fuel.liters, 1) + ' L (' + fmt(fuel.percent, 0) + '%)' : '';
  let fuelTone = 'unknown';
  if (fuel) fuelTone = fuel.percent <= 10 ? 'red' : fuel.percent <= 25 ? 'orange' : 'green';
  const fuelNotice = fuelTone === 'red' ? ' · Bijna leeg' : fuelTone === 'orange' ? ' · Voorraad laag' : '';
  $('rangeKm').textContent=fuel?'± '+fmt(fuel.range_km,0):'—';
  $('tankRange').textContent=fuel?fuelNotice.replace(' · ',''):DATA.fuel_reason;
  $('capacityLink').hidden=!!Number(DATA.settings.tank_capacity_l);
  $('tankRange').hidden=!$('capacityLink').hidden || (fuel && !fuelNotice);
  $('tankTrack').hidden=!fuel;
  setVehicleGauge('tankTrack', fuel?.percent, fuelTone);

  const fractions = [];
  if (oil.remaining_km != null && oil.interval_km > 0) fractions.push(oil.remaining_km / oil.interval_km);
  if (oil.remaining_days != null && oil.interval_days > 0) fractions.push(oil.remaining_days / oil.interval_days);
  const remaining = oil.reminder ? 0 : fractions.length ? 100 * Math.min(...fractions) : null;
  const oilTone = remaining == null ? 'unknown' : remaining <= 10 ? 'red' : remaining <= 35 ? 'orange' : 'green';
  setVehicleGauge('oilTrack', remaining, oilTone);
  $('oilNext').textContent = oil.reminder ? 'Nu controleren' : oil.remaining_km != null
    ? 'Controle over ± ' + fmt(Math.max(0, oil.remaining_km), 0) + ' km' : '';
  const oilDetail = [];
  if (oil.remaining_days != null) oilDetail.push(oil.remaining_days <= 0 ? 'Controle vandaag' : 'Over ± ' + fmt(oil.remaining_days, 0) + ' dagen');
  if (oil.consumption_l_per_1000 != null) oilDetail.push('Bijvulverbruik ± ' + fmt(oil.consumption_l_per_1000, 3) + ' L/1.000 km');
  else if (oilDetail.length) oilDetail.push('Bijvulverbruik nog onbekend');
  $('oilEstimateDetail').textContent = oilDetail.join(' · ') || unknown;
  $('oilDashboardWarning').textContent = oil.warning_label ? '⚠ ' + oil.warning_label : '';
  const date = $('lastOilDate');
  const distance = $('lastOilDistance');
  if (oil.last_ok_date) {
    $('lastOilLabel').textContent='✓ Laatste goede controle';
    date.dateTime=oil.last_ok_date;
    date.textContent=new Date(oil.last_ok_date+'T12:00:00').toLocaleDateString('nl-NL',{day:'numeric',month:'long',year:'numeric'});
    distance.textContent=oil.since_ok_km==null?'Afstand onbekend':fmt(oil.since_ok_km,Number.isInteger(oil.since_ok_km)?0:1)+' km geleden';
  } else {
    $('lastOilLabel').textContent='Nog geen goede controle geregistreerd';
    date.removeAttribute('datetime');
    date.textContent=distance.textContent='';
  }
  $('yearEfficiency').textContent = year.km_per_liter == null ? '—' : '1 : ' + fmt(year.km_per_liter, 1);
  $('yearCostKm').textContent = year.fuel_cost_per_km == null ? '—' : '€ ' + fmt(year.fuel_cost_per_km, 2);
  $('yearNet').textContent = year.balance_after_fuel == null ? '—' : '€ ' + fmt(year.balance_after_fuel, 2);
  $('vehicleYear').textContent = year.year || '';
}

function renderSmartInsights(){
  const oil=DATA.oil_insight||{}, finance=DATA.monthly_finance||{}, year=DATA.annual_finance||{}, nav=DATA.finance_navigation||{};
  const oilStatus=$('smartOilStatus'),detail=$('smartOilDetail'),consumption=$('smartOilConsumption');
  if(oil.status==='no_history'){
    oilStatus.textContent='Nog geen historie';
    detail.textContent='Begin met het registreren van olieonderhoud of een peilcontrole.';
  }else{
    oilStatus.textContent=oil.reminder?'⚠️ Motoroliepeil controleren':'Volgende oliecontrole gepland';
    oilStatus.classList.toggle('insight-warn',Boolean(oil.reminder));
    detail.textContent='Advies: elke '+oil.interval_km.toLocaleString('nl-NL')+' km of '+oil.interval_days+
      ' dagen. Volgende grens: '+oil.next_km.toLocaleString('nl-NL')+' km / '+oil.next_date+
      (oil.learned?' · op basis van meerdere bijvullingen':' · voorlopig basisinterval')+
      (oil.level_attention?' · Laatst gemeten peil vraagt aandacht; controleer dit vóór verder rijden.':'');
  }
  consumption.textContent=oil.consumption_l_per_1000==null
    ? 'Geschat bijvulverbruik: nog onvoldoende meetgegevens'
    : 'Geschat bijvulverbruik: '+fmt(oil.consumption_l_per_1000,3)+' L / 1.000 km';
  $('financeSelectedMonth').textContent=nav.selected_month
    ? new Intl.DateTimeFormat('nl-NL',{month:'long',year:'numeric'}).format(new Date(nav.selected_month+'-01T12:00:00'))
    : 'Deze maand';
  $('financePrevMonth').disabled=!nav.has_previous;
  $('financeNextMonth').disabled=!nav.has_next;
  $('smartNetBalance').textContent=finance.balance_after_fuel==null?'Nog onvoldoende tankgegevens':money(finance.balance_after_fuel);
  $('financeYearTitle').textContent='Jaartotaal · '+(year.year||new Date().getFullYear());
  $('financeYearBalance').textContent=year.balance_after_fuel==null?'Nog onvoldoende tankgegevens':money(year.balance_after_fuel);
  $('financeYearDetails').textContent=fmt(year.business_km||0,1)+' zakelijke km · bruto '+
     money(year.gross_reimbursement||0)+' · brandstof '+
     (year.allocated_fuel_cost==null?'onbekend':money(year.allocated_fuel_cost))+
     ' · t/m '+(year.through_date||'vandaag')+
     ' · indicatief saldo vanaf eerste registratie dit jaar.';
  $('smartNetDetails').textContent=fmt(finance.business_km||0,1)+' zakelijke km · bruto '+
    money(finance.gross_reimbursement||0)+' · brandstof '+
    (finance.allocated_fuel_cost==null?'onbekend':money(finance.allocated_fuel_cost));
  $('smartNetNote').textContent=finance.prorated_month_boundary
    ? 'Schatting: ritdelen over maandgrens tijdsevenredig verdeeld; geen fiscale nettowinst.'
    : 'Schatting op basis van volle-tankcycli; geen fiscale nettowinst.';
}
function render(){let s=DATA.settings,p=DATA.period,f=DATA.period_full_tank;$('vehicleName').textContent=s.vehicle_name && s.vehicle_name!=='Mijn auto' ? s.vehicle_name : [s.vehicle_make,s.vehicle_model].filter(Boolean).join(' ') || 'Renault Captur';$('fuelType').textContent=s.fuel_type;$('odometer').textContent=DATA.current_odometer==null?'—':fmt(DATA.current_odometer,0);$('periodLabel').textContent=p.label;$('fuelCount').textContent=`${p.fuel_count} tankbeurt${p.fuel_count===1?'':'en'}`;$('kpiKm').textContent=`${fmt(p.km,1)} km`;$('kpiLiters').textContent=`${fmt(p.liters,2)} L`;$('kpiL100').textContent=f?.l100==null?'—':fmt(f.l100,2);$('kpiKmPerLiter').textContent=kmPerLiter(f);$('kpiCost').textContent=money(p.cost);$('kpiPrice').textContent=p.avg_price==null?'—':`${s.currency} ${fmt(p.avg_price,3)}`;$('kpiCost100').textContent=f?.cost100==null?'—':money(f.cost100);$('fullAvgKmPerLiter').textContent=kmPerLiter(f);if(f?.l100!=null){$('fullAvgVal').textContent=`${fmt(f.l100,2)} L/100 km`;$('fullAvgInfo').innerHTML=`${f.cycles} complete cyclus${f.cycles===1?'':'sen'}<br>${fmt(f.km,0)} km · ${fmt(f.liters,1)} L`}else{$('fullAvgVal').textContent='—';$('fullAvgInfo').textContent='Nog geen complete volle-tank cyclus in deze periode'};renderChart();renderStations();renderHistory();renderBusiness();renderSmartInsights();renderVehicleDashboard();$('eventCount').textContent=`${DATA.total_events} totaal`;document.querySelectorAll('.tab').forEach(b=>b.classList.toggle('active',b.dataset.period===PERIOD));document.querySelectorAll('.seg button').forEach(b=>b.classList.toggle('active',b.dataset.metric===METRIC));switchView(VIEW,false)}
function renderChart(){let c=$('chart');c.innerHTML='';let vals=DATA.chart.map(x=>Number(x[METRIC]??0)||0),max=Math.max(...vals,1);DATA.chart.forEach(x=>{let w=document.createElement('div');w.className='bar-wrap';let value=Number(x[METRIC]??0)||0,pct=value<=0?1:Math.max(3,value/max*88);let label=METRIC==='cost'?`${DATA.settings.currency}${fmt(value,0)}`:METRIC==='liters'?`${fmt(value,1)}L`:METRIC==='l100'?`${fmt(value,1)}`:`${fmt(value,0)}`;w.innerHTML=`<div class="bar-val">${value?label:''}</div><div class="bar ${METRIC==='l100'?'orange':''}" style="height:${pct}%"></div><div class="bar-label">${x.label}</div>`;c.appendChild(w)})}
function renderStations(){let box=$('stationStats'),arr=DATA.station_stats||[];$('stationCount').textContent=arr.length?`${arr.length} locatie${arr.length===1?'':'s'}`:'';box.innerHTML='';if(!arr.length){box.innerHTML='<div class="empty">In deze periode zijn nog geen tanklocaties opgeslagen.</div>';return}arr.forEach(x=>{let r=document.createElement('div');r.className='station-row';let map=x.google_maps_uri?`<a class="maplink" target="_blank" rel="noopener" href="${escAttr(x.google_maps_uri)}">📍</a>`:'';r.innerHTML=`<div class="station-icon">⛽</div><div><strong>${esc(x.name)}</strong><small>${x.count}× getankt · ${fmt(x.liters,1)} L · ${money(x.cost)}<br>gem. ${x.avg_price==null?'—':DATA.settings.currency+' '+fmt(x.avg_price,3)}/L${x.address?'<br>'+esc(x.address):''}</small></div>${map}`;box.appendChild(r)})}
function renderHistory(){
 renderEvents($('history'), DATA.recent);
 renderEvents($('fuelHistory'), DATA.fuel_history);
}
function renderEvents(h, events){
 h.innerHTML='';
 if(!events.length && h.id==='fuelHistory'){h.textContent='Nog geen tankbeurten.';return}
 if(!events.length){h.innerHTML='<div class="empty">Nog geen registraties. Voeg je eerste kilometerstand of tankbeurt toe.</div>';return}events.forEach(e=>{let d=document.createElement('div');d.className='event';let fuel=e.type==='fuel',station=e.station_display||e.station||'',desc=fuel?`${fmt(e.liters,2)} L · ${DATA.settings.currency} ${fmt(e.price_per_liter,3)}/L${station?' · '+esc(station):''}`:`+${fmt(e.delta_km,1)} km`,map=e.google_maps_uri?`<a class="maplink" target="_blank" rel="noopener" href="${escAttr(e.google_maps_uri)}">📍</a>`:'',receipt=e.receipt_archive_id?`<a class="linkbtn" target="_blank" rel="noopener" href="api/receipt-archive/${e.receipt_archive_id}">Bon bekijken</a><a class="linkbtn" href="api/receipt-archive/${e.receipt_archive_id}?download=1" download>Downloaden</a>`:e.receipt_path?`<a class="receipt-link" target="_blank" rel="noopener" href="api/receipt/${e.id}">Bon bekijken</a>`:'';d.innerHTML=`<div class="event-icon">${fuel?'⛽':'🛣️'}</div><div><strong>${fuel?'Tankbeurt':'Kilometerstand'} · ${fmt(e.odometer,0)} km</strong><small>${e.date_label} ${e.time_label} · ${desc}${fuel && DATA.excluded_fills.includes(e.created_at)?'<br>⚠ Afwijkend verbruik, controleer tankbeurt':''}${e.kilometer_conflict?'<br>⚠️ Kilometerconflict — afstand/verbruik uitgesloten':''}${e.station_address?'<br>'+esc(e.station_address):''}${e.note?'<br>'+esc(e.note):''}</small></div><div class="right">${fuel?`<b>${money(e.cost)}</b>`:`<b>${fmt(e.delta_km,1)} km</b>`}<div class="event-actions">${map}${receipt}${fuel?`<button type="button" class="fuel-receipt-action" onclick="openFuelReceiptLink(${e.id})">📎 Bon toevoegen</button>`:'' }<button class="trash" onclick="removeEvent(${e.id})">🗑️</button></div></div>`;h.appendChild(d)})}
function switchView(view,remember=true){VIEW=['auto','business','oil','fuel'].includes(view)?view:'auto';document.body.classList.toggle('oil-view',VIEW==='oil');document.body.classList.toggle('fuel-view',VIEW==='fuel');document.querySelectorAll('.view').forEach(v=>v.classList.toggle('active',v.id===`view-${VIEW}`));document.querySelectorAll('.view-tab').forEach(b=>{b.classList.toggle('active',b.dataset.view===VIEW);if(b.dataset.view===VIEW)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current')});if(remember&&VIEW==='oil'&&typeof loadOilHistory==='function')loadOilHistory();if(remember)localStorage.setItem('rit_tank_view',VIEW)}
document.querySelectorAll('.view-tab').forEach(b=>b.onclick=()=>{switchView(b.dataset.view);
 if (VIEW === 'fuel') {
   window.scrollTo(0,0);
   openFuel();
 } else window.scrollTo({top:0,behavior:'smooth'})});VIEW=localStorage.getItem('rit_tank_view')||'auto';
function smartTripAction(){if(!DATA)return;let active=DATA.business?.active_trip;if(active){switchView('business');$('bizHero').scrollIntoView({block:'start',behavior:'smooth'})}else openTripPoint('start')}
function renderBusiness(){let b=DATA.business||{},p=b.period||{},y=b.year||{},a=b.active_trip,primary=$('tripPrimaryLabel');if(primary)primary.textContent=a?'Actieve rit bekijken':'Rit starten';let csv=$('bizCsvLink'),pdf=$('bizPdfLink'),scsv=$('settingsBusinessCsv'),spdf=$('settingsBusinessPdf');if(csv)csv.href=`api/business.csv?period=${PERIOD}`;if(pdf)pdf.href=`api/business.pdf?period=${PERIOD}`;if(scsv)scsv.href=`api/business.csv?period=${PERIOD}`;if(spdf)spdf.href=`api/business.pdf?period=${PERIOD}`;$('bizPeriodLabel').textContent=DATA.period.label;$('bizTripCount').textContent=`${p.trips||0} rit${p.trips===1?'':'ten'}`;$('bizKm').textContent=`${fmt(p.business_km||0,1)} km`;$('bizPrivateKm').textContent=`${fmt(p.private_km||0,1)} km`;$('bizPrivateYear').textContent=`${fmt(y.private_km||0,1)} km`;$('bizTrips').textContent=String(p.trips||0);$('bizStops').textContent=String(p.stops||0);$('bizAvg').textContent=`${fmt(p.avg_km||0,1)} km`;let hero=$('bizHero'),actions=$('bizHeroActions');actions.innerHTML='';if(a){hero.classList.add('active-trip');$('bizHeroTitle').textContent=a.purpose||`${a.trip_type_label||'Rit'} actief`;let os=b.odometer_suggestion||{};if(os.active){$('bizHeroInfo').innerHTML=`${a.trip_type_label||'Rit'}${a.client?' · '+esc(a.client):''} · ${fmt(a.km||0,1)} km · ${a.stop_count||0} locatie${a.stop_count===1?'':'s'}<br>Laatste: ${esc(a.last_location||'—')}<br><br>🛰️ <b>Live GPS-afstand</b><br><span id="liveTripTrackedKm">${fmt(os.tracked_km||0,1)} km</span><br>Laatste tellerstand<br><b id="liveTripBaseOdometer">${os.base_odometer!=null?fmt(os.base_odometer,0)+' km':'—'}</b><br>Voorgestelde eindstand<br><b id="liveTripSuggestedOdometer">${os.suggested_odometer!=null?fmt(os.suggested_odometer,0)+' km':'—'}</b><span id="liveTripWarning">${os.suggestion_reliable===false&&os.distance_warning?`<br>⚠️ ${esc(os.distance_warning)}`:''}</span>`}else $('bizHeroInfo').innerHTML=`${a.trip_type_label||'Rit'} · ${fmt(a.km||0,1)} km · ${a.stop_count||0} locaties`;actions.className='biz-actions';actions.innerHTML='<button class="biz-next" onclick="openTripPoint(\'stop\')">📍 Volgende adres</button><button class="biz-finish" onclick="openTripPoint(\'finish\')">🏁 Rit afsluiten</button>'}else{hero.classList.remove('active-trip');$('bizHeroTitle').textContent='Geen actieve rit';$('bizHeroInfo').textContent='Start een rit en leg bij elk adres de locatie en kilometerstand vast.';actions.className='';actions.innerHTML='<button class="biz-start" onclick="openTripPoint(\'start\')">＋ Nieuwe rit</button>'}renderBusinessHistory(b.recent_trips||[]);renderAudit(b.audit||[])}
async function confirmAssistant(id){try{await api(`api/assistant/${id}/confirm`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({trip_type:'business'})});toast('Zakelijk bevestigd');reloadData()}catch(e){toast(e.message,true)}}
async function dismissAssistant(id){try{await api(`api/assistant/${id}`,{method:'DELETE'});toast('Suggestie gesloten');reloadData()}catch(e){toast(e.message,true)}}
let ADDR_ARRIVAL=null,ADDR_RESULTS=[],ADDR_SELECTED=null,ADDR_SIDE='destination';
function updateAssistantRouteUI(x){if(!x)return;let origin=x.origin_name||'Onbekende vertrekplek',destination=x.destination_name||'Onbekende bestemming';$('addrCurrentOrigin').textContent=origin+(x.origin_manually_corrected?' · ✏️ Handmatig gecorrigeerd':'');$('addrCurrentLabel').textContent=destination+(x.destination_manually_corrected?' · ✏️ Handmatig gecorrigeerd':'');$('assistantRoute').textContent=`${origin} → ${destination}`;$('addrPreview').classList.remove('show');$('addrResults').innerHTML='';$('addrUseBtn').disabled=true}
function chooseAssistantRouteSide(side){ADDR_SIDE=side;$('addrQueryLabel').textContent=side==='origin'?'Zoek nieuw vertrekadres':'Zoek nieuwe aankomst';$('addrQuery').value='';$('addrResults').innerHTML='';$('addrPreview').classList.remove('show');$('addrUseBtn').disabled=true;$('addrQuery').focus()}
async function openAssistantAddressCorrection(id){await openAssistantComplete(id);if(!ADDR_ARRIVAL)return;guideTo('assistantRouteSection');chooseAssistantRouteSide('destination')}
async function searchAssistantAddress(){let q=$('addrQuery').value.trim();if(!q){toast('Vul een adres of zoekterm in.',true);return}try{let r=await api('api/places/search-address',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query:q})});ADDR_RESULTS=r.places||[];renderAssistantAddressResults()}catch(e){toast(e.message,true)}}
function renderAssistantAddressResults(){let list=$('addrResults');list.innerHTML='';if(!ADDR_RESULTS.length){list.innerHTML='<div class="empty" style="padding:6px 0">Geen adressen gevonden.</div>';return}ADDR_RESULTS.forEach((p,i)=>{let d=document.createElement('div');d.className='known-row';d.style.cursor='pointer';d.innerHTML=`<b>${esc(p.name||p.address||'Adres')}</b><br><small>${esc(p.address||'')}</small>`;d.onclick=()=>selectAssistantAddressResult(i);list.appendChild(d)})}
function assistantRoutePayload(){let address=ADDR_SELECTED.address||ADDR_SELECTED.name,part={latitude:ADDR_SELECTED.latitude,longitude:ADDR_SELECTED.longitude,address,place_id:ADDR_SELECTED.place_id||null};return {[ADDR_SIDE]:part}}
async function selectAssistantAddressResult(i){ADDR_SELECTED=ADDR_RESULTS[i];if(!ADDR_SELECTED)return;let selected=ADDR_SELECTED.name||ADDR_SELECTED.address||'—';$('addrPreviewOrigin').textContent=ADDR_SIDE==='origin'?selected:ADDR_ARRIVAL?.origin_name||'—';$('addrPreviewLabel').textContent=ADDR_SIDE==='destination'?selected:ADDR_ARRIVAL?.destination_name||'—';$('addrPreviewDetail').textContent=ADDR_SELECTED.address||'';$('addrPreviewDistance').textContent='Bezig met berekenen…';$('addrPreviewOdo').textContent='—';$('addrUseBtn').disabled=true;$('addrPreview').classList.add('show');try{let r=await api(`api/assistant/${ADDR_ARRIVAL.id}/preview-route`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(assistantRoutePayload())});let km=r.distance_m!=null?r.distance_m/1000:null;$('addrPreviewDistance').textContent=km!=null?`${fmt(km,1)} km ${r.distance_source==='route'?'via wegroute':'GPS-schatting'}`:'Afstand nog onbekend';$('addrPreviewOdo').textContent=r.suggested_odometer!=null?`${fmt(r.suggested_odometer,0)} km`:'—';$('addrUseBtn').disabled=false}catch(e){$('addrPreviewDistance').textContent='Kon afstand niet berekenen';$('addrUseBtn').disabled=true;toast(e.message,true)}}
async function useAssistantAddressResult(){if(!ADDR_SELECTED||!ADDR_ARRIVAL){toast('Kies eerst een adres uit de resultaten.',true);return}try{await api(`api/assistant/${ADDR_ARRIVAL.id}/correct-route`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(assistantRoutePayload())});let fresh=await api('api/assistant/arrivals'),updated=(fresh.arrivals||[]).find(v=>Number(v.id)===Number(ADDR_ARRIVAL.id));if(!updated)throw new Error('Bijgewerkt voorstel niet gevonden.');ADDR_ARRIVAL=updated;ASSISTANT_ITEM=updated;updateAssistantRouteUI(updated);ADDR_SELECTED=null;ADDR_RESULTS=[];$('addrQuery').value='';await reloadData();let current=(DATA.business?.assistant?.pending||[]).find(v=>Number(v.id)===Number(updated.id));if(current){ADDR_ARRIVAL=current;ASSISTANT_ITEM=current;updateAssistantRouteUI(current)}guideTo('assistantRouteSection');toast('Route aangepast en controle bijgewerkt')}catch(e){toast(e.message,true)}}
function setAssistantType(type){ASSISTANT_TYPE='business';$('assistantBusiness').classList.toggle('active',true)}
async function openAssistantComplete(id){
  let request=(openAssistantComplete.request||0)+1;openAssistantComplete.request=request;
  try {
    let fresh=await api('api/assistant/arrivals'),x=(fresh.arrivals||[]).find(v=>Number(v.id)===Number(id));
    if(request!==openAssistantComplete.request)return;
    if(!x){toast('Dit voorstel is al verwerkt.');reloadData();return}
    if(!x.is_next_to_review){toast('Deze rit is nog niet aan de beurt. Handel eerst de eerdere rit af.',true);return}
    let preserve=ASSISTANT_ITEM?.id===x.id&&$('assistantModal').classList.contains('show')?{
      value:$('assistantPhysicalValue').value,start:$('assistantStartOdo').value,checked:$('assistantPhysicalConfirmed').checked}:null;
    ASSISTANT_ITEM=x;ASSISTANT_TYPE='business';
    let p=x.proposal||{},active=DATA.business?.active_trip,last=active?.stops?.at(-1);
    let usable=p.suggested_odometer!=null&&p.route_complete&&(!last||Number(last.odometer)===Number(p.start_odometer));
    $('assistantId').value=x.id;ADDR_ARRIVAL=x;ADDR_RESULTS=[];ADDR_SELECTED=null;updateAssistantRouteUI(x);
    $('assistantReason').textContent=`${x.date_label} · ${x.suggestion_reason||'Wordt als zakelijke rit opgeslagen.'}${x.suggested_type==='business'?' · Regelzekerheid '+Math.round(Number(x.suggestion_confidence||0)*100)+'%':''}`;
    $('assistantStartOdo').value=last?.odometer??p.start_odometer??'';
    $('assistantStartOdo').disabled=!!active;$('arrivalOdoChecked').checked=false;
    $('arrivalFinish').checked=false;$('arrivalFinishWrap').style.display=active?'block':'none';
    $('arrivalEditor').hidden=usable;
    $('arrivalProposal').classList.toggle('show',usable);
    $('arrivalOdoValue').textContent=usable?fmt(p.suggested_odometer,0):'—';
    $('arrivalOdoDetail').textContent=`+ ${fmt(p.gps_km,1)} GPS-km · vertrek ${fmt(p.start_odometer,0)} km${p.calibration?.ready?' · persoonlijke correctie toegepast':''}. Controleer de echte teller.`;
    $('arrivalSave').textContent=usable?'✓ Alles akkoord':'Gecontroleerde rit opslaan';
    if(!usable)$('assistantReason').textContent+=' · Geen volledig GPS-voorstel: controleer beide tellerstanden.';
    setAssistantType(ASSISTANT_TYPE);openModal('assistantModal');
    initOdometerWheel('assistant',usable?p.suggested_odometer:Number(last?.odometer??p.start_odometer??DATA.current_odometer??0));
    $('assistantPhysicalValue').value=usable?p.suggested_odometer:'';
    $('assistantPhysicalConfirmed').checked=false;
    if(preserve){$('assistantPhysicalValue').value=preserve.value;$('assistantStartOdo').value=preserve.start;$('assistantPhysicalConfirmed').checked=preserve.checked;}
  } catch(e){toast(e.message,true)}
}
function editArrivalProposal(){
  let value=$('assistantOdo').value;$('arrivalEditor').hidden=false;
  initOdometerWheel('assistant',value);
  $('arrivalProposal').classList.remove('show');$('arrivalSave').textContent='Gecontroleerde rit opslaan';
}
async function saveAssistantArrival(){
  if(!ASSISTANT_ITEM||$('arrivalSave').disabled)return;
  if(!$('assistantPhysicalConfirmed').checked){toast('Controleer en bevestig beide fysieke tellerstanden.',true);return}
  ASSISTANT_TYPE='business';
  if($('assistantStartOdo').value===''){toast('Vul de vertrekstand in.',true);editArrivalProposal();return}
  let payload={physical_confirmed:true,trip_id:DATA.business?.active_trip?.id??null,trip_type:ASSISTANT_TYPE,start_odometer:$('assistantStartOdo').value,odometer:$('assistantPhysicalValue').value,
    odometer_checked:$('arrivalOdoChecked').checked,finish:$('arrivalFinish').checked};
  await submitPhysical(`api/assistant/${ASSISTANT_ITEM.id}/complete`,payload,async()=>{
    closeModal('assistantModal');toast('Gecontroleerde aankomst opgeslagen');ASSISTANT_ITEM=null;await reloadData();
  });
}
function renderBusinessHistory(arr){let box=$('businessHistory');box.innerHTML='';if(!arr.length){box.innerHTML='<div class="empty">Nog geen ritten in deze periode.</div>';return}arr.forEach(t=>{let d=document.createElement('div');d.className='trip-card';let stops=(t.stops||[]).map((x,i)=>{let icon=x.fuel_event_id?'⛽':(i===0?'●':(i===t.stops.length-1&&t.status==='completed'?'🏁':'•'));let map=x.google_maps_uri?`<a target="_blank" rel="noopener" href="${escAttr(x.google_maps_uri)}">📍</a>`:'';return `<div class="trip-stop"><div class="dot">${icon}</div><div><b>${esc(x.location_address||x.location_label||'Adres nog niet beschikbaar')}</b><small>${x.date_label} ${x.time_label} · ${fmt(x.odometer,0)} km${i?` · +${fmt(x.segment_km,1)} km`:''}${i&&x.segment_trip_type_label?` <span class="leg-pill ${x.segment_trip_type}">${esc(x.segment_trip_type_label)}</span>`:''}${x.fuel_event_id?' · ⛽ Tankbeurt':''}${x.note?'<br>'+esc(x.note):''}</small></div>${map}</div>`}).join(''),type=t.trip_type||'business';d.innerHTML=`<div class="trip-top"><div><strong>${esc(t.purpose||t.trip_type_label||'Rit')}${t.client?' · '+esc(t.client):''}</strong><small>${t.started_label||''}${t.status==='active'?' · ACTIEF':''}</small><span class="trip-type-pill ${type}">${esc(t.trip_type_label||'Zakelijk')}</span></div><div class="trip-km">${fmt(t.km||0,1)} km</div></div>${t.deviating_route?`<div class="tax-note">Afwijkende route: ${esc(t.deviating_route)}</div>`:''}<div class="trip-route">${stops}</div><div class="trip-actions"><button class="editbtn" onclick="openTripEdit(${t.id})">✏️</button><button class="trash" onclick="removeBusinessTrip(${t.id})">🗑️</button></div>`;box.appendChild(d)})}
function renderAudit(arr){let box=$('auditHistory');if(!box)return;box.innerHTML='';if(!arr.length){box.innerHTML='<div class="empty">Nog geen wijzigingen.</div>';return}arr.forEach(a=>{let d=document.createElement('div');d.className='audit-row';d.innerHTML=`<b>${esc(a.label||a.action)} · ${esc(a.entity_type||'')}</b><small>${esc(a.date_label||'')} ${a.entity_id?`· #${a.entity_id}`:''}</small>`;box.appendChild(d)})}
async function removeBusinessTrip(id){if(!confirm('Deze rit en de gekoppelde kilometerpunten verwijderen? De verwijdering wordt in het logboek vastgelegd.'))return;try{await api(`api/business/${id}`,{method:'DELETE'});toast('Rit verwijderd');reloadData()}catch(e){toast(e.message,true)}}
let EDIT_STOPS=[],EDIT_REQUEST=0,EDIT_ADDRESS_STATE=new Map();
function originalEditAddress(stop){return stop.edit_address??(stop.report_address==='Adres ontbreekt'?'':stop.report_address||'')}
function updateEditSaveState(){
  $('editTripSave').disabled=EDIT_STOPS.some(stop=>{
    let value=$('editAddress'+stop.id).value,state=EDIT_ADDRESS_STATE.get(stop.id);
    return value!==originalEditAddress(stop)&&(!state?.selected||state.selected.address!==value);
  });
}
function editAddressInput(id){
  let state=EDIT_ADDRESS_STATE.get(id);if(!state)return;
  clearTimeout(state.timer);++state.request;state.selected=null;
  $('editChoices'+id).innerHTML='';
  let query=$('editAddress'+id).value.trim();
  $('editStatus'+id).textContent='Selecteer een volledig adres uit de Google-resultaten.';
  updateEditSaveState();
  if(query.length>=3)state.timer=setTimeout(()=>searchEditAddress(id),350);
}
async function searchEditAddress(id){
  let state=EDIT_ADDRESS_STATE.get(id);if(!state)return;
  clearTimeout(state.timer);let request=++state.request,session=EDIT_REQUEST,query=$('editAddress'+id).value.trim();
  if(query.length<3)return;
  let current=()=>session===EDIT_REQUEST&&EDIT_ADDRESS_STATE.get(id)===state&&state.request===request;
  $('editStatus'+id).textContent='Google-adressen zoeken…';
  try{
    let stop=EDIT_STOPS.find(s=>s.id===id),location={latitude:stop?.latitude,longitude:stop?.longitude};
    let result=await api('api/places/search-address',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query,location})});
    if(!current())return;
    let box=$('editChoices'+id);box.innerHTML='';
    let places=(result.places||[]).filter(p=>p.place_id&&p.address);
    $('editStatus'+id).textContent=places.length?'Kies je volledige adres · Google Maps':'Geen Google-adressen gevonden. Vul straat, huisnummer en plaats in en probeer opnieuw.';
    places.forEach(p=>{
      let button=document.createElement('button');button.type='button';button.className='guide-next';button.textContent=p.address;
      // Keep touch/click selection intact when the iOS keyboard loses focus.
      button.onpointerdown=e=>e.preventDefault();
      button.onclick=()=>{
        if(!current())return;
        clearTimeout(state.timer);++state.request;state.selected=p;
        $('editAddress'+id).value=p.address;box.innerHTML='';
        $('editStatus'+id).textContent='Geselecteerd via Google Maps: '+p.address;
        $('editAddress'+id).blur();updateEditSaveState();
      };box.appendChild(button);
    });
    box.scrollIntoView({block:'nearest'});
  }catch(e){if(current()){$('editChoices'+id).innerHTML='';$('editStatus'+id).textContent='Google-adressen zoeken is niet gelukt. Het oorspronkelijke adres blijft bewaard. Probeer opnieuw.'}}
}
function fitTripEditViewport(){
  let viewport=window.visualViewport,modal=$('tripEditModal');
  if(!viewport)return;
  modal.style.top=viewport.offsetTop+'px';modal.style.height=viewport.height+'px';modal.style.bottom='auto';
}
if(typeof window!=='undefined'&&window.visualViewport){window.visualViewport.addEventListener('resize',fitTripEditViewport);window.visualViewport.addEventListener('scroll',fitTripEditViewport)}
async function openTripEdit(id,stopId){
  let request=++EDIT_REQUEST;
  EDIT_ADDRESS_STATE.forEach(s=>clearTimeout(s.timer));EDIT_ADDRESS_STATE.clear();
  try{
    let data=await api(`api/business/${Number(id)}/edit`);if(request!==EDIT_REQUEST)return;
    let t=data.trip;EDIT_STOPS=data.stops||[];
    EDIT_STOPS.forEach(stop=>EDIT_ADDRESS_STATE.set(stop.id,{request:0,selected:null,timer:null}));
    $('editTripId').value=id;$('editTripPurpose').value=t.purpose||'';$('editTripClient').value=t.client||'';$('editTripRoute').value=t.deviating_route||'';$('editTripNote').value=t.note||'';
    $('editTripStops').innerHTML=EDIT_STOPS.map((stop,i)=>`<div class="report-issue" id="editStop${stop.id}"><b>Stop ${i+1}</b><div class="field"><label for="editAddress${stop.id}">Volledig adres</label><input id="editAddress${stop.id}" type="search" maxlength="500" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="search" aria-describedby="editStatus${stop.id}" oninput="editAddressInput(${stop.id})" onfocus="searchEditAddress(${stop.id})" value="${escAttr(originalEditAddress(stop))}"><div id="editChoices${stop.id}" class="address-choices edit-address-choices"></div><div id="editStatus${stop.id}" class="tax-note" role="status" aria-live="polite">Bestaand adres blijft behouden totdat je een ander adres selecteert.</div><button type="button" class="linkbtn" onclick="searchEditAddress(${stop.id})">Opnieuw zoeken</button></div><div class="field"><label for="editOdo${stop.id}">Tellerstand</label><input id="editOdo${stop.id}" type="number" min="0" step="0.1" inputmode="decimal" value="${escAttr(stop.odometer??'')}"></div><div class="field"><label for="editTime${stop.id}">Datum en tijd</label><input id="editTime${stop.id}" type="datetime-local" value="${escAttr((stop.created_at||'').slice(0,16))}"></div></div>`).join('');
    $('editType').value='';$('editType').options[0].textContent='Behouden · '+({business:'zakelijk',private:'privé',mixed:'gemengd'}[t.trip_type]||'zakelijk');
    $('tripEditModal').oninput=()=>previewEdit(t.trip_type);previewEdit(t.trip_type);
    $('editTripSave').disabled=false;openModal('tripEditModal');if(typeof window!=='undefined')fitTripEditViewport();if(stopId)setTimeout(()=>$('editStop'+stopId)?.scrollIntoView({block:'center'}),50);
  }catch(e){toast(e.message,true)}
}
async function saveTripEdit(){
  let id=$('editTripId').value,payload={purpose:$('editTripPurpose').value,client:$('editTripClient').value,deviating_route:$('editTripRoute').value,note:$('editTripNote').value,stops:[]};
  if($('editType').value)payload.trip_type=$('editType').value;
  for(let stop of EDIT_STOPS){
    let change={id:stop.id},address=$('editAddress'+stop.id).value,odo=$('editOdo'+stop.id).value,date=$('editTime'+stop.id).value;
    if(address!==originalEditAddress(stop)){
      let selected=EDIT_ADDRESS_STATE.get(stop.id)?.selected;
      if(!selected||selected.address!==address){toast('Selecteer voor ieder gewijzigd adres een Google-resultaat.',true);return}
      change.address=selected.address;change.place_id=selected.place_id;
    }
    if(odo!==String(stop.odometer??''))change.odometer=odo;
    if(date!==(stop.created_at||'').slice(0,16))change.created_at=date;
    if(Object.keys(change).length>1)payload.stops.push(change);
  }
  try{await api(`api/business/${id}/edit`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});closeModal('tripEditModal');toast('Correctie opgeslagen en gelogd');reloadData();if($('pdfPeriodModal').classList.contains('show'))await runReportValidation()}catch(e){toast(e.message,true)}
}
function showTripOdoProposal(sug){let proposed=Number(sug?.suggested_odometer),tracked=Number(sug?.tracked_km||0);if(sug?.suggested_odometer==null||!sug?.active||!Number.isFinite(proposed)||tracked<=0)return false;initOdometerWheel('trip',proposed);$('tripOdoSuggestedValue').textContent=proposed.toLocaleString('nl-NL');let samples=Number(sug?.sample_count||0),sampleText=samples?` · ${samples} GPS-${samples===1?'meting':'metingen'}`:'',warning=sug?.suggestion_reliable===false&&sug?.distance_warning?` ⚠️ ${sug.distance_warning}`:'';$('tripOdoSuggestedDetail').textContent=`+ ${tracked.toLocaleString('nl-NL',{minimumFractionDigits:1,maximumFractionDigits:1})} km sinds het vorige adres${sampleText}. ${sug.calibration?.ready?'Persoonlijke correctie toegepast. ':''}Controleer bij twijfel de teller.${warning}`;$('tripOdoSuggestion').classList.add('show');$('tripOdoEditor').hidden=true;$('tripOdoStepHint').textContent='Voorstel op basis van je gereden route';return true}
function acceptTripOdoSuggestion(){TRIP_ODO_MANUAL=false;$('tripOdoSuggestion').classList.remove('show');$('tripOdoEditor').hidden=true;guideTo('tripStepLocation',80)}
function editTripOdoSuggestion(){TRIP_ODO_MANUAL=true;$('tripOdoSuggestion').classList.remove('show');let value=$('tripOdo').value;$('tripOdoEditor').hidden=false;initOdometerWheel('trip',value);$('tripOdoStepHint').textContent='Scroll om de berekende stand te corrigeren';setTimeout(()=>$('tripOdoEditor').scrollIntoView({behavior:'smooth',block:'center'}),80)}
let TRIP_PROPOSAL_REQUEST=0;
async function refreshTripOdoProposal(request){
  let controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
  let current=()=>request===TRIP_PROPOSAL_REQUEST;
  try{
    let sug=await api('api/business/odometer-suggestion',{signal:controller.signal});
    if(!current())return;
    DATA.business.odometer_suggestion=sug;
    if(!showTripOdoProposal(sug)){
      $('tripOdoEditor').hidden=false;initOdometerWheel('trip',$('tripOdo').value);
      $('tripOdoStepHint').textContent='Onvoldoende of onderbroken GPS-data — controleer de teller';
    }
  }catch(e){
    if(!current())return;
    $('tripOdoEditor').hidden=false;initOdometerWheel('trip',$('tripOdo').value);
    $('tripOdoStepHint').textContent='Voorstel niet beschikbaar — controleer de teller';
  }finally{clearTimeout(timer)}
}
async function openTripPoint(mode){clearTimeout(TRIP_SEARCH_TIMER);TRIP_MODE=mode;++TRIP_PROPOSAL_REQUEST;++TRIP_ADDRESS_REQUEST;++TRIP_ROUTE_PREVIEW_REQUEST;TRIP_GPS=null;resetTripHouseLookup();$('tripManualBox').hidden=true;$('tripAddressChoices').innerHTML='';$('tripManualAddress').value='';$('tripOdoChecked').checked=false;TRIP_LOCATION=null;TRIP_SEGMENT_TYPE='business';TRIP_ODO_MANUAL=false;let active=DATA.business?.active_trip;$('tripModalTitle').textContent=mode==='start'?'Rit starten':mode==='finish'?'Rit afsluiten':'Tussenstop vastleggen';$('tripStartFields').style.display=mode==='start'?'block':'none';$('tripFinishFields').style.display=mode==='finish'?'block':'none';$('tripHomeButton').hidden=false;$('tripSchoolButton').hidden=false;$('tripDate').value=localInputNow();$('tripStopNote').value='';if(mode==='start'){$('tripPurpose').value='klantbezoek';$('tripClient').value='';$('tripTripNote').value=''};if(mode==='finish')$('tripDeviatingRoute').value=active?.deviating_route||'';$('tripLocationTitle').textContent='📍 Nog geen locatie vastgelegd';$('tripLocationDetail').textContent='Kies hieronder de juiste locatie.';$('tripGoogleAttrib').style.display='none';$('tripSaveButton').textContent=mode==='start'?'Registratie starten':mode==='finish'?'Ritregistratie afsluiten':'Locatie opslaan';$('tripOdoSuggestion').classList.remove('show');$('tripOdoEditor').hidden=mode!=='start';$('tripOdoStepHint').textContent=mode==='start'?'Laatste stand is vooringesteld':'Berekende stand ophalen…';initOdometerWheel('trip',DATA.current_odometer??0);if(mode!=='start')await refreshTripOdoProposal(TRIP_PROPOSAL_REQUEST);initPhysicalTrip(mode,active);openModal('tripModal');setTimeout(()=>{if(document.activeElement!==$('physicalTripValue'))$('physicalTripCard').scrollIntoView({block:'start'})},80)}
let TRIP_SEARCH_TIMER=null,TRIP_ADDRESS_REQUEST=0,TRIP_ROUTE_PREVIEW_REQUEST=0,TRIP_ADDRESSES=[],TRIP_GPS=null;
let TRIP_STREET_CONTEXT='',TRIP_HOUSE_TIMER=null,TRIP_HOUSE_REQUEST=0;
function resetTripHouseLookup(){
 clearTimeout(TRIP_HOUSE_TIMER);++TRIP_HOUSE_REQUEST;TRIP_STREET_CONTEXT='';
 $('tripHouseNumber').value='';$('tripHouseResults').innerHTML='';$('tripHouseStatus').textContent='';
 $('tripHouseSearchBox').hidden=true;
}
function enableTripManualSearch(){
 resetTripHouseLookup();++TRIP_ADDRESS_REQUEST;
 $('tripManualBox').hidden=false;$('tripManualAddress').focus();
}
async function captureTripLocation(){
 clearTimeout(TRIP_SEARCH_TIMER);++TRIP_ROUTE_PREVIEW_REQUEST;resetTripHouseLookup();
 let request=++TRIP_ADDRESS_REQUEST,title=$('tripLocationTitle'),detail=$('tripLocationDetail');
 TRIP_LOCATION=null;TRIP_GPS=null;TRIP_ADDRESSES=[];$('tripManualAddress').value='';$('tripManualBox').hidden=true;
 $('tripAddressChoices').innerHTML='';$('tripGoogleAttrib').style.display='none';
 title.textContent='📍 Locatie bepalen…';detail.textContent='Adressen in de buurt ophalen.';
 try{
  let loc=await resolveLocation();if(request!==TRIP_ADDRESS_REQUEST)return;TRIP_GPS=loc;
  let r=await api('api/location/addresses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(loc)});
  if(request!==TRIP_ADDRESS_REQUEST)return;
  TRIP_ADDRESSES=r.addresses||[];
  const uncertain=loc.accuracy!=null&&Number.isFinite(Number(loc.accuracy))&&Number(loc.accuracy)>100;
  const reliable=!!(r.street&&r.town&&r.street_context&&!uncertain);
  if(reliable){
   TRIP_STREET_CONTEXT=r.street_context;
   $('tripHouseSearchBox').hidden=false;
   $('tripHouseLabel').textContent='Huisnummer zoeken in '+r.street+', '+r.town;
  }
  title.textContent='Kies het huisnummer van je afspraak';
  detail.textContent=uncertain?'GPS is te onnauwkeurig om de straat veilig vast te stellen. Kies eventueel een nabijgelegen adres of gebruik de vrije adreszoekfunctie.':
    reliable?r.street+', '+r.town+' · '+TRIP_ADDRESSES.length+' nabijgelegen BAG-adressen. Ontbreekt je nummer? Zoek hieronder alleen in deze straat.':
    'Straat of woonplaats niet betrouwbaar herkend. Kies eventueel een nabijgelegen adres of zoek een andere straat of plaats.';
  TRIP_ADDRESSES.forEach((a,i)=>{let b=document.createElement('button');b.type='button';b.className='guide-next';b.textContent=a.address+' · '+a.distance_m+' m';b.onclick=()=>chooseTripAddress(i);$('tripAddressChoices').appendChild(b)});
 }catch(e){
  if(request!==TRIP_ADDRESS_REQUEST)return;
  title.textContent=TRIP_GPS?'Adres handmatig bevestigen':'⚠️ Locatie niet vastgelegd';
  detail.textContent=e.message+' Gebruik zo nodig Andere straat of plaats zoeken.';
  toast(e.message,true);
 }
}
async function searchTripHouseNumber(){
 clearTimeout(TRIP_HOUSE_TIMER);let request=++TRIP_HOUSE_REQUEST;
 const context=TRIP_STREET_CONTEXT,scopeRequest=TRIP_ADDRESS_REQUEST,number=$('tripHouseNumber').value.trim();
 const results=$('tripHouseResults'),status=$('tripHouseStatus');
 results.innerHTML='';status.textContent='';
 if(!context||!number)return;
 try{
  const r=await api('api/location/house-number',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({street_context:context,house_number:number})});
  if(request!==TRIP_HOUSE_REQUEST||context!==TRIP_STREET_CONTEXT||scopeRequest!==TRIP_ADDRESS_REQUEST)return;
  const found=r.addresses||[];
  status.textContent=found.length?found.length+' BAG-adres'+(found.length===1?'':'sen')+' gevonden. Selecteer het volledige adres.':'Dit huisnummer bestaat niet in de herkende straat en woonplaats.';
  for(const address of found){
   const lat=Number(address.latitude),lon=Number(address.longitude);
   if(!Number.isFinite(lat)||!Number.isFinite(lon)||!address.address)continue;
   let b=document.createElement('button');b.type='button';b.className='guide-next';
   b.textContent=address.address;b.onclick=()=>confirmTripAddress(address.address,{latitude:lat,longitude:lon,source:'pdok_confirmed'});
   results.appendChild(b);
  }
 }catch(e){
  if(request===TRIP_HOUSE_REQUEST&&context===TRIP_STREET_CONTEXT&&scopeRequest===TRIP_ADDRESS_REQUEST)status.textContent=e.message;
 }
}
$('tripHouseNumber').addEventListener('input',()=>{
 clearTimeout(TRIP_HOUSE_TIMER);++TRIP_HOUSE_REQUEST;
 $('tripHouseResults').innerHTML='';$('tripHouseStatus').textContent='';
 if($('tripHouseNumber').value.trim())TRIP_HOUSE_TIMER=setTimeout(searchTripHouseNumber,350);
});
$('tripHouseNumber').addEventListener('keydown',event=>{
 if(event.key==='Enter'){event.preventDefault();searchTripHouseNumber()}
});
function chooseTripAddress(index){let address=TRIP_ADDRESSES[index];if(!address||!TRIP_GPS)return;$('tripManualAddress').value=address.address;confirmTripAddress(address.address,{...TRIP_GPS,latitude:address.latitude,longitude:address.longitude,source:'pdok_confirmed'})}
async function searchTripManualAddress(){
  let query=$('tripManualAddress').value.trim(),request=++TRIP_ADDRESS_REQUEST;
  clearTimeout(TRIP_SEARCH_TIMER);
  if(!query)return;
  try{
    let result=await api('api/places/search-address',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query})});
    if(request!==TRIP_ADDRESS_REQUEST)return;
    let places=result.places||[],box=$('tripAddressChoices');box.innerHTML='';
    $('tripGoogleAttrib').style.display=places.length?'block':'none';
    if(!places.length){box.innerHTML='<div class="empty">Geen adressen gevonden.</div>';return}
    places.slice(0,10).forEach(p=>{
      let b=document.createElement('button');b.type='button';b.className='guide-next';b.textContent=p.address||p.name||'Adres';
      b.onclick=()=>{
        let label=p.address||p.name||query;
        if(p.latitude!=null&&p.longitude!=null&&Number.isFinite(Number(p.latitude))&&Number.isFinite(Number(p.longitude))){
          confirmTripAddress(label,{...p,latitude:Number(p.latitude),longitude:Number(p.longitude),source:'provider_confirmed'});
        }else{toast('Dit adres heeft geen geldige coördinaten.',true)}
      };box.appendChild(b);
    });
  }catch(e){if(request===TRIP_ADDRESS_REQUEST)toast(e.message,true)}
}
function advanceTripAfterLocation(){if(TRIP_LOCATION)guideTo('tripSaveButton',80)}
async function confirmTripAddress(label,location){
  clearTimeout(TRIP_SEARCH_TIMER);resetTripHouseLookup();++TRIP_ADDRESS_REQUEST;
  $('tripManualAddress').value=label;
  TRIP_LOCATION={...location,place_id:location.place_id||'',address:label,manual_label:label};
  TRIP_SEGMENT_TYPE='business';
  let selected=TRIP_LOCATION,request=++TRIP_ROUTE_PREVIEW_REQUEST;
  $('tripLocationTitle').textContent='✓ Adres bevestigd';
  $('tripLocationDetail').textContent=label;
  for(let b of $('tripAddressChoices').children)b.classList.toggle('selected',b.textContent.startsWith(label+' ·'));
  advanceTripAfterLocation();
  if(TRIP_MODE==='start')return;
  try{
    let preview=await api('api/business/route-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({latitude:selected.latitude,longitude:selected.longitude})});
    if(TRIP_LOCATION!==selected||request!==TRIP_ROUTE_PREVIEW_REQUEST)return;
    let distance=preview.distance_m==null?null:Number(preview.distance_m);
    let detail=distance==null?'Afstand nog niet beschikbaar':fmt(distance/1000,1)+' km '+(preview.distance_source==='route'?'via wegroute':'GPS-schatting');
    if(preview.suggested_odometer!=null&&Number.isFinite(Number(preview.suggested_odometer))){
      let proposed=Number(preview.suggested_odometer);
      $('tripOdoSuggestedValue').textContent=fmt(proposed,0);
      $('tripOdoSuggestedDetail').textContent='Opnieuw berekend vanaf de vorige locatie ('+detail+'). Controleer de echte tellerstand.';
      if(!TRIP_ODO_MANUAL)initOdometerWheel('trip',proposed);
      $('tripOdoSuggestion').classList.add('show');
      if(!TRIP_ODO_MANUAL)$('tripOdoEditor').hidden=true;
      $('tripOdoStepHint').textContent='Voorstel bijgewerkt voor de geselecteerde bestemming';
      detail+=' · tellerstandsuggestie '+fmt(proposed,0)+' km';
    }
    $('tripLocationDetail').textContent=label+' · '+detail;
  }catch(e){
    if(TRIP_LOCATION===selected&&request===TRIP_ROUTE_PREVIEW_REQUEST)$('tripLocationDetail').textContent=label+' · Afstandsschatting niet beschikbaar';
  }
}
async function selectTripFixedLocation(path,buttonId,titleLabel){
  clearTimeout(TRIP_SEARCH_TIMER);++TRIP_ROUTE_PREVIEW_REQUEST;
  TRIP_LOCATION=null;TRIP_GPS=null;TRIP_ADDRESSES=[];resetTripHouseLookup();$('tripManualBox').hidden=true;
  $('tripManualAddress').value='';$('tripAddressChoices').innerHTML='';$('tripGoogleAttrib').style.display='none';
  $('tripLocationTitle').textContent=titleLabel+' selecteren…';$('tripLocationDetail').textContent='Vast adres ophalen.';
  let button=$(buttonId),request=++TRIP_ADDRESS_REQUEST;
  if(button)button.disabled=true;
  try{
    let place=await api(path);
    if(request!==TRIP_ADDRESS_REQUEST)return;
    if(!Number.isFinite(Number(place.latitude))||!Number.isFinite(Number(place.longitude)))throw new Error(titleLabel+' heeft geen geldige coördinaten.');
    await confirmTripAddress(place.address,{...place,latitude:Number(place.latitude),longitude:Number(place.longitude),source:place.source||'fixed_address'});
  }catch(e){
    if(request===TRIP_ADDRESS_REQUEST)toast(e.message,true);
  }finally{if(button)button.disabled=false}
}
async function selectTripHome(){return selectTripFixedLocation('api/places/home','tripHomeButton','🏠 Thuis')}
async function selectTripSchool(){return selectTripFixedLocation('api/places/school','tripSchoolButton','🏫 School')}
$('tripManualAddress').addEventListener('input',()=>{
  clearTimeout(TRIP_SEARCH_TIMER);++TRIP_ADDRESS_REQUEST;++TRIP_ROUTE_PREVIEW_REQUEST;TRIP_LOCATION=null;
  $('tripLocationTitle').textContent='Kies een adres uit de zoekresultaten';$('tripLocationDetail').textContent='';
  $('tripAddressChoices').innerHTML='';$('tripGoogleAttrib').style.display='none';
  if($('tripManualAddress').value.trim().length>=3)TRIP_SEARCH_TIMER=setTimeout(searchTripManualAddress,350);
});
$('tripManualAddress').addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();searchTripManualAddress()}});
// Physical odometer flow: proposals never own the physical input after initialization.
let PHYSICAL_PENDING=null,PHYSICAL_BUSY=false,PHYSICAL_GENERATION=0,PHYSICAL_START=null,PHYSICAL_MINIMUM=null,PHYSICAL_TRIP_ID=null;
let PHYSICAL_SESSION=null;
function physicalSession(){if(!PHYSICAL_SESSION)PHYSICAL_SESSION=Array.from(crypto.getRandomValues(new Uint8Array(24)),x=>x.toString(16).padStart(2,'0')).join('');return PHYSICAL_SESSION}
function physicalNumber(raw){let s=String(raw).trim();if(/^[0-9]{1,3}(\.[0-9]{3})+$/.test(s))s=s.replaceAll('.','');if(!/^[0-9]+([.,]0)?$/.test(s))return null;let n=Number(s.replace(',','.'));return Number.isSafeInteger(n)&&n>=0&&n<=999999?n:null}
function physicalInputValue(value){let n=physicalNumber(value);return n==null?'':n.toLocaleString('nl-NL')}
function selectPhysicalTripValue(input){const initial=input.value;let selectAll=()=>{if(input.value!==initial)return;try{input.select?.();input.setSelectionRange?.(0,input.value.length)}catch(e){}};selectAll();setTimeout(selectAll,0);setTimeout(selectAll,12)}
function physicalTripChanged(){TRIP_ODO_MANUAL=true;$('physicalTripConfirmed').checked=false;$('physicalConfirmButton').classList.remove('confirmed');cancelPhysicalCheck();renderPhysicalDistance()}
function physicalTripConsent(){TRIP_ODO_MANUAL=true;cancelPhysicalCheck();renderPhysicalDistance()}
function physicalDistanceKm(){let n=physicalNumber($('physicalTripValue').value);return n!=null&&PHYSICAL_START!=null?n-PHYSICAL_START:null}
function renderPhysicalDistance(){
  let n=physicalNumber($('physicalTripValue').value),km=physicalDistanceKm(),valid=n!=null&&(PHYSICAL_MINIMUM==null||n>=PHYSICAL_MINIMUM);
  if(TRIP_MODE==='start')$('physicalTripDistance').innerHTML=valid?'Klaar om deze stand fysiek te bevestigen.':'Vul een geldige tellerstand in.';
  else $('physicalTripDistance').innerHTML=valid&&km>=0?'Definitieve afstand volgens teller:<strong>'+esc(fmt(km,0))+' km</strong>':'Vul een geldige tellerstand in die niet lager is dan de vorige stand.';
  let confirm=$('physicalConfirmButton');
  if(!$('physicalTripConfirmed').checked)confirm.textContent=TRIP_MODE==='start'?'✓ Startstand bevestigen':TRIP_MODE==='finish'?'✓ Eindstand bevestigen':'✓ Tussenstand bevestigen';
  if(TRIP_MODE==='finish')$('tripSaveButton').textContent=valid&&km>=0?'✓ Rit afsluiten — '+fmt(km,0)+' km':'✓ Rit afsluiten';
}
function confirmPhysicalTripStep(){
  let n=physicalNumber($('physicalTripValue').value);
  if(n==null){toast('Vul de fysieke tellerstand in hele kilometers in.',true);$('physicalTripValue').focus();return}
  if(PHYSICAL_MINIMUM!=null&&n<PHYSICAL_MINIMUM){toast('De tellerstand mag niet lager zijn dan de vorige bevestigde stand ('+fmt(PHYSICAL_MINIMUM,0)+' km).',true);$('physicalTripValue').focus();return}
  $('physicalTripValue').value=physicalInputValue(n);$('physicalTripConfirmed').checked=true;TRIP_ODO_MANUAL=true;cancelPhysicalCheck();
  $('physicalConfirmButton').textContent='✓ Tellerstand bevestigd';$('physicalConfirmButton').classList.add('confirmed');
  $('tripStepLocation').hidden=false;renderPhysicalDistance();guideTo('tripStepLocation');
}
function initPhysicalTrip(mode,active){
  cancelPhysicalCheck();PHYSICAL_TRIP_ID=active?.id??null;
  let sug=DATA.business?.odometer_suggestion||{};
  PHYSICAL_START=mode==='start'?null:mode==='finish'?active?.start_odometer:active?.last_odometer;
  PHYSICAL_MINIMUM=mode==='start'?null:active?.last_odometer;
  $('physicalModeKicker').textContent=mode==='start'?'Kilometerstand':mode==='finish'?'Rit afsluiten':'Tussenstop';
  $('physicalTripHeading').textContent=mode==='start'?'Kilometerstand':mode==='finish'?'Werkelijke eindstand':'Kilometerstand';
  $('physicalTripInputLabel').textContent=mode==='start'?'Startstand':mode==='finish'?'Eindstand':'Tussenstand';
  $('physicalTripHelp').textContent=mode==='start'?'Lees de kilometerstand van je auto af.':mode==='finish'?'Controleer de kilometerstand op het dashboard van je auto.':'Lees de kilometerstand van je auto af.';
  $('physicalStartRow').hidden=mode==='start';
  $('physicalStartLabel').textContent=mode==='stop'?'Vorige bevestigde stand':'Startstand';
  $('physicalStart').textContent=PHYSICAL_START!=null?fmt(PHYSICAL_START,0)+' km':'—';
  let gps=mode==='finish'?sug.gps_total_km:sug.tracked_km;
  $('physicalGps').textContent=mode==='start'?'Nog niet gestart':gps!=null&&gps>0?fmt(gps,1)+' km':'Geen volledige meting';
  $('physicalProposal').textContent=mode==='start'?'—':sug.suggested_odometer!=null?fmt(sug.suggested_odometer,0)+' km':'Niet beschikbaar';
  $('physicalGpsWarning').textContent=mode==='start'?'':sug.gps_incomplete||sug.suggestion_reliable===false?'GPS-meting is mogelijk onvolledig. De fysieke tellerstand blijft leidend.':sug.gps_missing?'GPS ontbreekt of is niet voor de hele rit beschikbaar. De fysieke tellerstand blijft leidend.':'';
  let proposed=mode==='start'?DATA.current_odometer:sug.suggested_odometer;
  $('physicalTripValue').value=proposed!=null?physicalInputValue(proposed):'';
  $('physicalTripConfirmed').checked=false;$('physicalConfirmButton').classList.remove('confirmed');$('tripStepLocation').hidden=true;$('physicalGpsDetails').open=false;renderPhysicalDistance();fitPhysicalViewport();
}
function cancelPhysicalCheck(){PHYSICAL_PENDING=null;++PHYSICAL_GENERATION;if($('distanceModal'))closeModal('distanceModal')}
function physicalBusy(value){PHYSICAL_BUSY=value;for(let id of ['tripSaveButton','arrivalSave','distanceConfirm','physicalConfirmButton'])if($(id))$(id).disabled=value}
function showPhysicalCheck(check){
  $('distanceTitle').textContent=check.significant?'⚠️ Verschil gevonden':'⚠️ GPS controleren';
  let lines=[];if(check.significant)lines.push('De fysieke kilometerstand wijkt af van de GPS-meting. Controleer je tellerstand.');
  if(check.gps_incomplete)lines.push('De GPS-route lijkt onvolledig.');
  if(check.gps_missing)lines.push('GPS is niet voor de hele rit beschikbaar.');
  if(check.gps_insufficient)lines.push('Er zijn onvoldoende GPS-metingen voor een volledige controle.');
  $('distanceExplanation').textContent=lines.join('\n');
  let facts=[['GPS gemeten',check.gps_km==null?'Niet volledig beschikbaar':fmt(check.gps_km,1)+' km'],['Fysieke tellerafstand',fmt(check.odometer_km,0)+' km'],['Verschil',check.difference_km==null?'Niet te bepalen':(check.difference_km>0?'+':'')+fmt(check.difference_km,1)+' km'],['Relatief',check.relative_difference==null?'Niet te bepalen':fmt(check.relative_difference*100,1)+'%'],['Startteller',fmt(check.start_odometer,0)+' km'],['Eindteller',fmt(check.end_odometer,0)+' km']];
  $('distanceFacts').innerHTML=facts.map(([label,value])=>`<div><small>${esc(label)}</small><b>${esc(value)}</b></div>`).join('');
  $('distanceError').textContent='';document.activeElement?.blur();openModal('distanceModal');fitPhysicalViewport();$('distanceConfirm').focus({preventScroll:true});
}
async function submitPhysical(path,payload,onSaved,token=null){
  if(PHYSICAL_BUSY)return;
  let generation=PHYSICAL_GENERATION;physicalBusy(true);
  try{
    let response=await fetch(path,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-Trip-Session':physicalSession()},body:JSON.stringify({...payload,...(token?{confirmation_token:token}:{})})});
    let result=await response.json();
    if(generation!==PHYSICAL_GENERATION)return;
    if(response.status===409&&result.confirmation_required){PHYSICAL_PENDING={path,payload:structuredClone(payload),onSaved,token:result.confirmation_token};showPhysicalCheck(result.check);return}
    if(!response.ok)throw Error(result.error||'Opslaan mislukt. Controleer de rit opnieuw.');
    PHYSICAL_PENDING=null;closeModal('distanceModal');await onSaved(result);
  }catch(e){$('distanceError').textContent=e.message;toast(e.message,true)}finally{physicalBusy(false)}
}
async function confirmPhysicalCheck(){let pending=PHYSICAL_PENDING;if(!pending||PHYSICAL_BUSY)return;await submitPhysical(pending.path,pending.payload,pending.onSaved,pending.token)}
// Keep the focused odometer above the iOS keyboard in the sheet's own scrollport.
// visualViewport moves independently of the layout viewport in Safari and installed PWAs.
let PHYSICAL_INPUT_FRAME=0;
function revealFocusedOdometer(){
  const input=$('physicalTripValue'),modal=$('tripModal');
  if(document.activeElement!==input||!modal.classList.contains('show'))return;
  const sheet=modal.querySelector('.sheet'),header=sheet.querySelector('.sheethead');
  const field=input.getBoundingClientRect(),panel=sheet.getBoundingClientRect(),view=window.visualViewport;
  const viewTop=view?view.offsetTop:0,viewBottom=view?viewTop+view.height:window.innerHeight;
  const top=Math.max(panel.top,header.getBoundingClientRect().bottom,viewTop)+10;
  let bottom=Math.min(panel.bottom,viewBottom)-10;
  const action=$('physicalConfirmButton'),button=action.getBoundingClientRect();
  if(getComputedStyle(action).position==='sticky'&&button.top<bottom&&button.bottom>top)bottom=Math.min(bottom,button.top-8);
  const space=bottom-top;
  if(space<=0)return;
  // In a very short keyboard viewport, top-align instead of alternating between two impossible scroll positions.
  const delta=field.top<top||field.height>space?field.top-top:field.bottom>bottom?field.bottom-bottom:0;
  if(delta)sheet.scrollTop=Math.max(0,Math.min(sheet.scrollTop+delta,sheet.scrollHeight-sheet.clientHeight));
}
function schedulePhysicalInputReveal(){
  if(document.activeElement!==$('physicalTripValue')||!$('tripModal').classList.contains('show'))return;
  if(PHYSICAL_INPUT_FRAME)cancelAnimationFrame(PHYSICAL_INPUT_FRAME);
  PHYSICAL_INPUT_FRAME=requestAnimationFrame(()=>{PHYSICAL_INPUT_FRAME=0;revealFocusedOdometer()});
}
$('physicalTripValue').addEventListener('focus',schedulePhysicalInputReveal);
$('physicalTripValue').addEventListener('input',schedulePhysicalInputReveal);
function fitPhysicalViewport(){
  let view=window.visualViewport;
  if(view)for(let id of ['tripModal','fuelModal','assistantModal','distanceModal','tripSuccessModal']){
    let modal=$(id);
    if(modal){modal.style.top=view.offsetTop+'px';modal.style.height=view.height+'px';modal.style.bottom='auto'}
  }
  schedulePhysicalInputReveal();
  scheduleFuelInputReveal();
}
if(typeof window!=='undefined'){
  if(window.visualViewport){window.visualViewport.addEventListener('resize',fitPhysicalViewport);window.visualViewport.addEventListener('scroll',fitPhysicalViewport)}
  if(typeof window.addEventListener==='function')window.addEventListener('resize',fitPhysicalViewport);
}
function successLocation(stop){return stop?.location_address||stop?.location_label||stop?.manual_label||'—'}
function showTripSuccess(result){
  let trip=result?.trip||{},stops=trip.stops||[],start=stops[0]||{},end=stops.at?.(-1)||stops[stops.length-1]||{};
  $('tripSuccessStartLocation').textContent=successLocation(start);$('tripSuccessEndLocation').textContent=successLocation(end);
  $('tripSuccessStartOdo').textContent=start.odometer!=null?fmt(start.odometer,0)+' km':'—';$('tripSuccessEndOdo').textContent=end.odometer!=null?fmt(end.odometer,0)+' km':'—';
  $('tripSuccessDistance').textContent=trip.km!=null?fmt(trip.km,0)+' km':'—';
  $('tripSuccessDate').textContent=[end.date_label,end.time_label].filter(Boolean).join(' · ')||(end.created_at||'—');
  openModal('tripSuccessModal');fitPhysicalViewport();
}
async function newTripFromSuccess(){closeModal('tripSuccessModal');await reloadData();openTripPoint('start')}
async function overviewFromSuccess(){closeModal('tripSuccessModal');switchView('business');await reloadData()}
async function saveTripPoint(){
  if(PHYSICAL_BUSY)return;
  if(!$('physicalTripConfirmed').checked){toast('Bevestig eerst de fysieke tellerstand met de grote knop.',true);$('physicalTripValue').focus();return}
  if(!TRIP_LOCATION){toast('Leg eerst de locatie vast.',true);$('tripStepLocation').hidden=false;guideTo('tripStepLocation');return}
  if(TRIP_MODE!=='start')TRIP_SEGMENT_TYPE='business';
  let path=TRIP_MODE==='start'?'api/business/start':TRIP_MODE==='finish'?'api/business/finish':'api/business/stop';
  let payload={physical_confirmed:true,trip_id:PHYSICAL_TRIP_ID,odometer_checked:false,odometer:$('physicalTripValue').value,created_at:$('tripDate').value,latitude:TRIP_LOCATION.latitude,longitude:TRIP_LOCATION.longitude,location_accuracy:TRIP_LOCATION.accuracy??null,location_source:TRIP_LOCATION.source||'',place_id:TRIP_LOCATION.place_id||'',manual_label:TRIP_LOCATION.manual_label||'',note:$('tripStopNote').value,segment_trip_type:'business'};
  if(TRIP_MODE==='start'){payload.purpose=$('tripPurpose').value;payload.client=$('tripClient').value;payload.trip_note=$('tripTripNote').value}
  if(TRIP_MODE==='finish')payload.deviating_route=$('tripDeviatingRoute').value;
  let mode=TRIP_MODE;
  await submitPhysical(path,payload,async(result)=>{
    closeModal('tripModal');
    if(mode==='finish'){showTripSuccess(result);return}
    toast(mode==='start'?'Ritregistratie gestart':'Zakelijke etappe opgeslagen');
    switchView('business');await reloadData();
  });
}
function esc(s){let d=document.createElement('div');d.textContent=s||'';return d.innerHTML} function escAttr(s){return String(s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;')}
async function removeEvent(id){if(!confirm('Deze registratie verwijderen?'))return;try{await api(`api/events/${id}`,{method:'DELETE'});toast('Registratie verwijderd');reloadData()}catch(e){toast(e.message,true)}}
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{PERIOD=b.dataset.period;reloadData()});document.querySelectorAll('.seg button').forEach(b=>b.onclick=()=>{METRIC=b.dataset.metric;renderChart();document.querySelectorAll('.seg button').forEach(x=>x.classList.toggle('active',x===b))});document.querySelectorAll('.modal').forEach(m=>m.addEventListener('click',e=>{if(e.target===m)closeModal(m.id)}));
let PDF_EXPORT=null,PDF_REQUEST=0;
function previewEdit(type){
  const rate=Number(String(DATA.settings.km_reimbursement_rate||'0.25').replace(',','.'));
  function total(kind,read){
    let km=0,cents=0;
    for(let n=1;n<EDIT_STOPS.length;n++){
      const delta=Math.max(0,Math.round((read(EDIT_STOPS[n])-read(EDIT_STOPS[n-1]))*10)/10);
      km+=delta;
      if(kind==='business'||(kind==='mixed'&&EDIT_STOPS[n].segment_trip_type==='business'))cents+=Math.round(delta*rate*100+1e-8);
    }
    return fmt(km,1)+' km · '+money(cents/100);
  }
  $('editPreview').textContent='Huidig '+total(type,s=>s.odometer)+' → Nieuw '+total($('editType').value||type,s=>$('editOdo'+s.id).valueAsNumber);
}
let reviewFilter='open',focusKey='',reviewPeriod='',lastPosition=0;
const reviewLabels={resolved:'Opgelost',dismissed:'Terzijde gelegd',open:'Heropend'};
function reviewPost(body){
  return api('api/business/review',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({...Object.fromEntries(new URLSearchParams(REPORT_QUERY)),...body})});
}
async function setDecision(items,decision){
  const reason=prompt(reviewLabels[decision]+' · '+items.length+' melding(en)\nGeef een korte reden. De ritten blijven bewaard.');
  if(reason===null)return;
  if(!reason.trim())return toast('Vul een reden in.',true);
  try{
    await reviewPost({keys:Object.fromEntries(items.map(i=>[i.key,i.revision])),decision,reason});
    await runReportValidation();
  }catch(e){toast(e.message,true)}
}
function drawReview(){
  const {summary:s,issues,reviewed,history,period}=REPORT_CHECK, box=$('reportResults');
  const storage='review:'+REPORT_QUERY;
  if(reviewPeriod!==REPORT_QUERY){reviewPeriod=REPORT_QUERY;focusKey='';reviewFilter='open';lastPosition=0}
  const ordered=[...issues].sort((a,b)=>a.severity.localeCompare(b.severity)||a.code.localeCompare(b.code));
  const pending=ordered.filter(i=>reviewFilter==='open'||reviewFilter===i.severity);
  const el=(parent,tag,text,cls='')=>{
    const node=document.createElement(tag);node.className=cls;node.textContent=text;parent.append(node);return node;
  };
  function btn(parent,text,fn,cls=''){
    const b=el(parent,'button',text,'linkbtn '+cls);b.type='button';b.onclick=fn;return b;
  }
  box.replaceChildren();
  const top=el(box,'div','','report-issue report-'+REPORT_CHECK.status);
  el(top,'strong',period.label+' · '+s.trip_count+' zakelijke ritten');
  el(top,'p',fmt(s.business_km,1)+' km · '+money(Number(s.reimbursement)));
  el(top,'div',s.clean_trips+' van '+s.trip_count+' ritten zonder open punten');
  const bar=el(top,'progress','');bar.max=s.trip_count||1;bar.value=s.clean_trips;bar.setAttribute('aria-label','Ritten zonder open punten');
  el(top,'b',s.errors?'Eerst fouten corrigeren':s.warnings?'Controleer de waarschuwingen':'Klaar voor export');
  function focus(key){
    focusKey=key;
    try{if(key)localStorage.setItem(storage,key);else localStorage.removeItem(storage)}catch{}
    drawReview();($('reviewFocus')||box).scrollIntoView({block:'start'});
  }
  const filters=el(box,'div','','reviewActions');
  for(const [key,text] of [['open','Open '+issues.length],['error','Fouten '+s.errors],['warning','Waarschuwingen '+s.warnings],['done','Afgehandeld '+reviewed.length],['log','Historie']]){
    btn(filters,text,()=>{reviewFilter=key;focusKey='';drawReview()},reviewFilter===key?'current':'');
  }
  if(reviewFilter==='log'){
    if(!history.length)el(box,'p','Nog geen beoordelingen in deze periode.');
    for(const h of history)el(box,'p',h.created_at.slice(0,16).replace('T',' ')+' · Rit '+h.trip_id+' · '+h.title+' · '+reviewLabels[h.decision]+' · '+h.reason,'report-issue');
    return;
  }
  function card(parent,i){
    const c=el(parent,'article','','report-issue report-'+i.severity);
    el(c,'b','Rit '+i.trip_id+' · '+i.date.slice(0,16).replace('T',' '));
    el(c,'p',i.start_address+' → '+i.end_address);
    el(c,'div',fmt(i.start,1)+' → '+fmt(i.end,1)+' · '+fmt(i.km,1)+' km');
    if(i.state!=='open'){
      el(c,'p',reviewLabels[i.state]+' · '+i.reason);
      btn(c,'Heropenen',()=>setDecision([i],'open'));return;
    }
    el(c,'p',i.explanation);
    if(i.code==='active'){btn(c,'Actieve rit bekijken',()=>{closeModal('pdfPeriodModal');smartTripAction()});return}
    if(i.other)btn(c,'Vergelijk met rit '+i.other,()=>openTripEdit(i.other));
    if(i.previous!=null||i.following!=null)el(c,'small','Vorige eindstand '+(i.previous??'—')+' · Volgende beginstand '+(i.following??'—')+'. Privékilometers zijn mogelijk.');
    const hint=el(c,'p','');
    const address=i.code.endsWith('address_missing');
    if(address||/distance|odometer|speed/.test(i.code)){
      btn(c,address?'Zoek BAG-adressen':'Controleer route',async()=>{
        hint.textContent='Even zoeken…';
        try{
          const r=await reviewPost({decision:'hint',key:i.key});
          if(address){
            hint.textContent='PDOK / BAG · '+(r.addresses.map(a=>a.address).slice(0,3).join(' of ')||'Geen adres gevonden')+'. Controleer het huisnummer bij Aanpassen.';
          }else{
            const km=r.distance_m/1000;
            hint.textContent=r.type==='route'?'Geschatte route '+fmt(km,1)+' km. Bij deze beginstand zou de eindstand circa '+fmt(Number(i.start)+km,1)+' zijn. Controleer de werkelijke teller.':'Hemelsbreed '+fmt(km,1)+' km. Gebruik de werkelijke tellerstand.';
          }
        }catch(e){hint.textContent=e.message}
      });
    }
    const actions=el(c,'div','','reviewActions');
    btn(actions,'Aanpassen',()=>openTripEdit(i.trip_id,i.stop_id),'current');
    if(i.severity==='warning'){
      btn(actions,'Opgelost',()=>setDecision([i],'resolved'));
      btn(actions,'Melding wegzetten',()=>setDecision([i],'dismissed'));
    }
    btn(actions,'Rit verwijderen',async()=>{
      if(!confirm('Hele rit '+i.trip_id+' en gekoppelde ritpunten definitief verwijderen?\nDe declaratie daalt met '+fmt(i.total_km,1)+' km en '+money(i.amount)+'.'))return;
      try{await api('api/business/'+i.trip_id,{method:'DELETE'});await reloadData();await runReportValidation()}catch(e){toast(e.message,true)}
    },'danger');
  }
  if(focusKey&&pending.length){
    let n=pending.findIndex(i=>i.key===focusKey);
    if(n<0)n=Math.min(lastPosition,pending.length-1);
    lastPosition=n;focusKey=pending[n].key;
    try{localStorage.setItem(storage,focusKey)}catch{}
    const panel=el(box,'div','');panel.id='reviewFocus';
    el(panel,'h3',(n+1)+' / '+pending.length+' · '+pending[n].title);
    const nav=el(panel,'div','','reviewActions');
    btn(nav,'Vorige',()=>focus(pending[n-1].key)).disabled=n===0;
    btn(nav,'Overslaan',()=>focus(pending[(n+1)%pending.length].key)).disabled=pending.length===1;
    btn(nav,'Volgende',()=>focus(pending[n+1].key)).disabled=n===pending.length-1;
    btn(nav,'Alle groepen',()=>focus(''));
    card(panel,pending[n]);return;
  }
  focusKey='';
  if(pending.length){
    let saved;
    try{saved=pending.find(i=>i.key===localStorage.getItem(storage))}catch{}
    btn(box,saved?'Controle hervatten':'Stap voor stap controleren',()=>focus((saved||pending[0]).key),'current');
  }
  const groups=new Map();
  for(const i of reviewFilter==='done'?reviewed:pending){
    if(!groups.has(i.code))groups.set(i.code,[]);
    groups.get(i.code).push(i);
  }
  if(!groups.size)el(box,'p','Geen meldingen in deze selectie.');
  for(const items of groups.values()){
    const first=items[0],group=el(box,'details','','report-issue report-'+first.severity);
    el(group,'summary',(first.severity==='error'?'Fout':'Let op')+' · '+first.title+' ('+items.length+')');
    if(items.length>1&&first.severity==='warning'&&first.state==='open'){
      btn(group,'Groep als opgelost markeren',()=>setDecision(items,'resolved'));
    }
    for(const i of items)card(group,i);
  }
}

let REPORT_CHECK=null,REPORT_QUERY='',REPORT_FORMAT='pdf',REPORT_REQUEST=0,REPORT_TIMER=null;
function openPdfSelector(event,format='pdf'){
  event?.preventDefault();REPORT_FORMAT=format;let now=new Date();$('pdfRange').value='month';$('pdfMonthLabel').hidden=false;$('pdfYear').value=now.getFullYear();$('pdfYears').innerHTML=Array.from({length:12},(_,i)=>`<option value="${now.getFullYear()-5+i}"></option>`).join('');$('pdfMonth').innerHTML=['Januari','Februari','Maart','April','Mei','Juni','Juli','Augustus','September','Oktober','November','December'].map((m,i)=>`<option value="${i+1}">${m}</option>`).join('');$('pdfMonth').value=now.getMonth()+1;openModal('pdfPeriodModal');runReportValidation();
}
function scheduleReportValidation(){REPORT_CHECK=null;REPORT_REQUEST++;$('reportExportButton').disabled=true;$('reportResults').textContent='Ritten controleren...';clearTimeout(REPORT_TIMER);REPORT_TIMER=setTimeout(runReportValidation,300)}
async function runReportValidation(){
  clearTimeout(REPORT_TIMER);let request=++REPORT_REQUEST;REPORT_CHECK=null;$('reportExportButton').disabled=true;$('pdfPeriodError').textContent='';$('reportResults').textContent='Ritten controleren...';
  let year=Number($('pdfYear').value),month=Number($('pdfMonth').value),period=$('pdfRange').value;
  if(!Number.isInteger(year)||year<1900||year>9998){$('reportResults').textContent='';$('pdfPeriodError').textContent='Kies een geldig jaar.';return}
  REPORT_QUERY=`period=${period}&year=${year}`+(period==='month'?`&month=${month}`:'');
  try{
    let result=await api('api/business/validate?'+REPORT_QUERY);if(request!==REPORT_REQUEST)return;REPORT_CHECK=result;
    let summary=result.summary,format=REPORT_FORMAT.toUpperCase();
    drawReview();
    $('reportExportButton').textContent=summary.warnings?`⚠ ${format} genereren met ${summary.warnings} aandachtspunten`:`✅ ${format} genereren`;
    $('reportExportButton').disabled=summary.errors>0;
    if(summary.errors)$('pdfPeriodError').textContent='Corrigeer eerst de fouten voordat je de zakelijke kilometerdeclaratie genereert.';
  }catch(e){if(request===REPORT_REQUEST){$('reportResults').textContent='';$('pdfPeriodError').textContent=e.message}}
}
function confirmPdfPeriod(){
  if(!REPORT_CHECK||REPORT_CHECK.summary.errors)return;
  if(REPORT_CHECK.summary.warnings){$('reportWarningText').textContent=`Er zijn nog ${REPORT_CHECK.summary.warnings} aandachtspunten. Wil je de ${REPORT_FORMAT.toUpperCase()} toch genereren?`;$('reportWarningContinue').textContent=`Toch ${REPORT_FORMAT.toUpperCase()} genereren`;openModal('reportWarningModal');return}
  generateCheckedReport(false);
}
async function generateCheckedReport(allowWarnings){
  if(!REPORT_CHECK||REPORT_CHECK.summary.errors)return;
  closeModal('reportWarningModal');let url=`api/business.${REPORT_FORMAT}?${REPORT_QUERY}`+(allowWarnings?'&allow_warnings=true':'');
  if(REPORT_FORMAT==='pdf'){closeModal('pdfPeriodModal');openPdfExport(url);return}
  $('reportExportButton').disabled=true;
  try{let response=await fetch(url,{cache:'no-store'});if(!response.ok){let error=await response.json();throw new Error(error.error||'CSV maken mislukt.')}let blob=await response.blob(),objectUrl=URL.createObjectURL(blob),link=document.createElement('a');link.href=objectUrl;link.download='zakelijke_kilometerregistratie_export.csv';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(objectUrl),1000);closeModal('pdfPeriodModal')}
  catch(e){toast(e.message,true);await runReportValidation()}
  finally{if(REPORT_CHECK)$('reportExportButton').disabled=REPORT_CHECK.summary.errors>0}
}
function closePdfPreview(){++PDF_REQUEST;closeModal('pdfModal');document.body.classList.remove('pdf-preview-open','printing-pdf');$('pdfPages').innerHTML='';if(PDF_EXPORT)URL.revokeObjectURL(PDF_EXPORT.url);PDF_EXPORT=null}
function printPdfPreview(){if(!PDF_EXPORT)return;document.body.classList.add('printing-pdf');try{window.print()}catch(e){document.body.classList.remove('printing-pdf');$('pdfStatus').textContent='Afdrukken niet beschikbaar. Gebruik Delen om de PDF naar een print-app te sturen.'}}
window.addEventListener('afterprint',()=>document.body.classList.remove('printing-pdf'));
async function openPdfExport(source){let url;if(typeof source==='string')url=source;else{source.preventDefault();url=source.currentTarget.href}let request=++PDF_REQUEST;if(PDF_EXPORT)URL.revokeObjectURL(PDF_EXPORT.url);PDF_EXPORT=null;openModal('pdfModal');document.body.classList.add('pdf-preview-open');$('pdfStatus').textContent='PDF voorbereiden…';$('pdfPages').innerHTML='';$('pdfShare').disabled=true;$('pdfPrint').disabled=true;$('pdfDrive').disabled=true;$('pdfDownload').hidden=true;let controller=new AbortController(),timer=setTimeout(()=>controller.abort(),90000);try{let previewUrl=url.replace('api/business.pdf','api/business/pdf-preview'),response=await fetch(previewUrl,{cache:'no-store',signal:controller.signal}),report=await response.json();if(!response.ok)throw new Error(report.error||'PDF maken mislukt. Log zo nodig opnieuw in.');if(request!==PDF_REQUEST)return;if(!Array.isArray(report.pages)||!report.pdf_base64)throw new Error('Geen rapport ontvangen.');let bytes=Uint8Array.from(atob(report.pdf_base64),c=>c.charCodeAt(0)),file=new File([bytes],report.filename,{type:'application/pdf'}),objectUrl=URL.createObjectURL(file);PDF_EXPORT={file,url:objectUrl};$('pdfPages').innerHTML=report.pages.map(svg=>'<div class="pdf-page">'+svg+'</div>').join('');$('pdfDownload').href=objectUrl;$('pdfDownload').download=report.filename;$('pdfDownload').hidden=false;$('pdfPrint').disabled=false;try{$('pdfShare').disabled=!(navigator.canShare&&navigator.canShare({files:[file]}))}catch(e){$('pdfShare').disabled=true}$('pdfDrive').disabled=!DATA.app?.backup?.configured;$('pdfStatus').textContent=report.filename+' · '+report.pages.length+' pagina’s'+($('pdfShare').disabled?' · Bestandsdeling is hier niet beschikbaar; afdrukken en downloaden wel.':'')}catch(e){if(request===PDF_REQUEST)$('pdfStatus').textContent=e.name==='AbortError'?'PDF maken duurt te lang. Probeer één maand of controleer het logboek.':e.message}finally{clearTimeout(timer)}}
async function sharePdf(){if(!PDF_EXPORT)return;try{await navigator.share({files:[PDF_EXPORT.file],title:'Rittenregistratie'})}catch(e){if(e.name!=='AbortError')toast('Delen niet beschikbaar. Gebruik Openen of Downloaden.',true)}}
async function archivePdf(){if(!PDF_EXPORT)return;let exported=PDF_EXPORT;$('pdfDrive').disabled=true;try{let encoded=await new Promise((resolve,reject)=>{let reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=()=>reject(new Error('PDF kon niet worden gelezen.'));reader.readAsDataURL(exported.file)});let result=await api('api/backup/pdf',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pdf_base64:encoded,filename:exported.file.name})});if(PDF_EXPORT===exported)$('pdfStatus').textContent='Permanent in Google Drive bewaard: '+result.name}catch(e){toast(e.message,true)}finally{if(PDF_EXPORT===exported)$('pdfDrive').disabled=false}}
let wheels={};
function createWheel(id,values,initial,onchange){
 let el=$(id),previous=wheels[id];if(previous?.timer)clearTimeout(previous.timer);el.onscroll=null;el.innerHTML='';
 values.forEach((v,i)=>{let x=document.createElement('div');x.className='wheel-item';x.textContent=v;x.dataset.idx=i;el.appendChild(x)});
 let w={el,values,index:Math.max(0,values.indexOf(initial)),timer:null};wheels[id]=w;
 w.select=(idx,fromScroll=false)=>{if(wheels[id]!==w)return;let previousIndex=w.index;w.index=Math.max(0,Math.min(values.length-1,idx));[...el.children].forEach((x,i)=>x.classList.toggle('sel',i===w.index));onchange?.(fromScroll&&w.index!==previousIndex)};
 requestAnimationFrame(()=>{if(wheels[id]!==w)return;el.scrollTop=w.index*50;w.select(w.index);el.onscroll=()=>{clearTimeout(w.timer);w.timer=setTimeout(()=>{if(wheels[id]===w)w.select(Math.round(el.scrollTop/50),true)},70)}});return w
}
function wheelVal(id){return wheels[id]?.values[wheels[id].index]}
function initOdometerWheel(prefix,initial){let n=Math.max(0,Math.min(999999,Math.round(Number(initial)||0))),digits=String(n).padStart(6,'0').split('').map(Number),box=$(prefix+'OdoWheels');box.innerHTML='';for(let i=0;i<6;i++){let w=document.createElement('div');w.className='wheel odo-wheel';w.id=prefix+'OdoD'+i;box.appendChild(w);createWheel(w.id,Array.from({length:10},(_,x)=>x),digits[i],()=>updateOdometerWheel(prefix))}updateOdometerWheel(prefix);let last=DATA?.current_odometer;let lastEl=$(prefix+'OdoLast');if(lastEl)lastEl.textContent=last==null?'Nog geen vorige kilometerstand':`Laatste geregistreerde stand: ${fmt(last,0)} km`}
function updateOdometerWheel(prefix){let raw='';for(let i=0;i<6;i++)raw+=String(wheelVal(prefix+'OdoD'+i)??0);let value=Number(raw),hidden=$(prefix+'Odo'),display=$(prefix+'OdoDisplay');if(hidden)hidden.value=value;if(display)display.textContent=value.toLocaleString('nl-NL')}

let LAST_FUEL_PRICE=null;
function preferredFuelPrice(){if(LAST_FUEL_PRICE!==null)return LAST_FUEL_PRICE;try{let raw=localStorage.getItem('rit_tank_last_fuel_price'),value=Number(raw);if(raw!==null&&Number.isFinite(value)&&value>0&&value<=10)return value}catch(e){}return DATA.latest_fuel?.price_per_liter??1.899}
function rememberFuelPrice(value){if(!Number.isFinite(value)||value<=0)return;LAST_FUEL_PRICE=value;try{localStorage.setItem('rit_tank_last_fuel_price',String(value))}catch(e){}}
// Raw digits are the sole source of truth. Displayed commas never feed back into calculations.
const FUEL_INPUT_RULES={odometer:{scale:0,max:999999,id:'fuelOdo'},liters:{scale:2,max:25000,id:'fuelLitersInput'},price:{scale:3,max:10000,id:'fuelPriceInput'}};
let FUEL_DIGITS={odometer:'',liters:'',price:''};
let FUEL_PENDING_REPLACE=null;
function fuelNormalizeDigits(raw){return String(raw??'').replace(/[^0-9]/g,'').replace(/^0+(?=[0-9])/,'')}
function fuelFormatDigits(digits,scale){let n=(fuelNormalizeDigits(digits)||'0').padStart(scale+1,'0');return scale?n.slice(0,-scale)+','+n.slice(-scale):n}
function fuelNumber(kind){return Number(FUEL_DIGITS[kind]||'0')}
function fuelSetDigits(kind,raw){
 const rule=FUEL_INPUT_RULES[kind],digits=fuelNormalizeDigits(raw),num=Number(digits||0),error=$('fuelInputError');
 if(!Number.isSafeInteger(num)||num>rule.max){
  const field=$(rule.id);field.value=fuelFormatDigits(FUEL_DIGITS[kind],rule.scale);
  if(document.activeElement===field)field.setSelectionRange(field.value.length,field.value.length);
  error.textContent=kind==='odometer'?'Kilometerstand: maximaal 999.999 gehele kilometers.':kind==='liters'?'Liters: maximaal 250,00 L.':'Literprijs: maximaal € 10,000.';
  return false;
 }
 error.textContent='';FUEL_DIGITS[kind]=digits;
 const input=$(rule.id);input.value=fuelFormatDigits(digits,rule.scale);
 if(document.activeElement===input)input.setSelectionRange(input.value.length,input.value.length);
 updateFuelTotal();return true;
}
function fuelSelectAll(input){FUEL_PENDING_REPLACE=input.id;input.select()}
function fuelBeforeInput(event,kind){
 if(!event.cancelable)return;
 const type=event.inputType||'',input=event.currentTarget,all=input.selectionStart===0&&input.selectionEnd===input.value.length,replace=all||FUEL_PENDING_REPLACE===input.id;
 let next=FUEL_DIGITS[kind];
 if(type.startsWith('delete'))next=replace?'':next.slice(0,-1);
 else if(type.startsWith('insert')){
  const content=event.data??event.dataTransfer?.getData('text/plain');
  if(content==null)return;
  const inserted=String(content).replace(/[^0-9]/g,'');
  if(!inserted){event.preventDefault();return}
  next=(replace?'':next)+inserted;
 }else return;
 event.preventDefault();FUEL_PENDING_REPLACE=null;fuelSetDigits(kind,next);
}
function fuelInput(event,kind){fuelSetDigits(kind,event.currentTarget.value)}
function fuelClear(kind){fuelSetDigits(kind,'');const input=$(FUEL_INPUT_RULES[kind].id);input.focus();input.setSelectionRange(input.value.length,input.value.length)}
function fuelDone(){if($('fuelModal').contains(document.activeElement))document.activeElement.blur()}
// Limit focus scrolling to the newly focused fuel field inside its scrollable sheet.
const FUEL_FOCUS_ORDER=['fuelOdo','fuelLitersInput','fuelPriceInput','fuelStation','fuelAddress','fuelNote','fuelDate'];
let FUEL_FOCUS_FRAME=0;
function fuelRevealFocused(){
 const modal=$('fuelModal'),input=document.activeElement;
 if(!modal.classList.contains('show')||!input||!FUEL_FOCUS_ORDER.includes(input.id))return;
 const sheet=$('fuelSheet'),head=sheet.querySelector('.sheethead'),pane=sheet.getBoundingClientRect(),field=input.getBoundingClientRect(),view=window.visualViewport;
 const viewTop=view?view.offsetTop:0,viewBottom=view?viewTop+view.height:window.innerHeight;
 const top=Math.max(pane.top,head.getBoundingClientRect().bottom,viewTop)+8,bottom=Math.min(pane.bottom,viewBottom)-8;
 if(bottom<=top)return;
 const delta=field.top<top||field.height>bottom-top?field.top-top:field.bottom>bottom?field.bottom-bottom:0;
 if(delta)sheet.scrollTop=Math.max(0,Math.min(sheet.scrollTop+delta,sheet.scrollHeight-sheet.clientHeight));
}
function scheduleFuelInputReveal(){
 if(!$('fuelModal').classList.contains('show'))return;
 if(FUEL_FOCUS_FRAME)cancelAnimationFrame(FUEL_FOCUS_FRAME);
 FUEL_FOCUS_FRAME=requestAnimationFrame(()=>{FUEL_FOCUS_FRAME=0;fuelRevealFocused()});
}
function fuelFocusNext(id){
 const next=$(id);
 if(!$('fuelModal').classList.contains('show')||!next||!FUEL_FOCUS_ORDER.includes(id))return;
 next.focus({preventScroll:true});
 fuelSyncKeyboardNav();
 scheduleFuelInputReveal();
}
function fuelSyncKeyboardNav(){
 const index=FUEL_FOCUS_ORDER.indexOf(document.activeElement?.id);
 if(index<0)return;
 $('fuelKeyboardNav').hidden=false;
 $('fuelKeyboardPrev').disabled=index===0;
 $('fuelKeyboardNext').disabled=index===FUEL_FOCUS_ORDER.length-1;
}
function fuelFocusRelative(direction){
 const index=FUEL_FOCUS_ORDER.indexOf(document.activeElement?.id);
 if(index<0)return;
 const target=index+direction;
 if(target>=0&&target<FUEL_FOCUS_ORDER.length)fuelFocusNext(FUEL_FOCUS_ORDER[target]);
}
function fuelAdvance(event,nextId){
 if(event.key!=='Enter'||event.isComposing)return;
 event.preventDefault();
 if(nextId)fuelFocusNext(nextId);
 else fuelDone();
}

function fuelValues(){return{liters:fuelNumber('liters')/100,price:fuelNumber('price')/1000}}
function updateFuelTotal(){const cents=Math.round(fuelNumber('liters')*fuelNumber('price')/1000);$('fuelTotal').textContent=(DATA?.settings?.currency||'€')+' '+fmt(cents/100,2)}
function initFuelInputs(){
 const last=DATA.latest_fuel||{},liters=last.liters,price=preferredFuelPrice(),odo=DATA.current_odometer;
 FUEL_DIGITS={odometer:'',liters:'',price:''};FUEL_PENDING_REPLACE=null;
 fuelSetDigits('odometer',odo==null?'':String(Math.round(Number(odo))));
 fuelSetDigits('liters',liters==null?'':String(Math.round(Number(liters)*100)));
 fuelSetDigits('price',price==null?'':String(Math.round(Number(price)*1000)));
 $('fuelOdoLast').textContent=odo==null?'Nog geen vorige kilometerstand':'Laatste geregistreerde stand: '+fmt(odo,0)+' km';
}
let fuelDraft = null;
function resetFuelPhoto(){
  $('fuelCamera').value='';
  $('scanStatus').textContent='';
  $('needReceipt').close();
  $('fuelPrompt').close();
  fuelDraft=null;
}
$('fuelCamera').onchange=()=>{
  if(fuelDraft && $('fuelCamera').files.length) $('fuelPrompt').showModal();
};
$('fuelPrompt').oncancel=()=>{ $('fuelCamera').value='' };
async function chooseFuelPhoto(accepted){
  const draft=fuelDraft, file=$('fuelCamera').files[0];
  $('fuelPrompt').close();
  $('fuelCamera').value='';
  if(!accepted || !file || !draft) return;
  clearFuelConflictWarning();
  draft.processing=true;
  $('fuelSaveButton').disabled=true;
  $('scanStatus').textContent='Foto verwerken…';
  try {
    const photo=await imageAsJpeg(file);
    if(photo.length>9700000) throw new Error('Foto te groot. Scan opnieuw.');
    draft.photo=photo;
    if(draft===fuelDraft) $('scanStatus').textContent='✓ Bon klaar om te koppelen bij opslaan';
  } catch(error) {
    if(draft===fuelDraft) $('scanStatus').textContent=error.message;
  } finally {
    draft.processing=false;
    if(draft===fuelDraft) $('fuelSaveButton').disabled=false;
  }
  if(draft===fuelDraft && draft.photo)await saveFuel();
}
function openFuel(){
 if(!DATA)return;
 resetFuelPhoto();
 const token=Array.from(crypto.getRandomValues(new Uint8Array(16)), x=>x.toString(16).padStart(2,'0')).join('');
 fuelDraft={token,photo:'',saving:false,processing:false};
 clearFuelConflictWarning();$('fuelSaveButton').disabled=false;FUEL_LOCATION=null;FUEL_PLACE=null;PLACE_RESULTS=[];
 $('fuelDate').value=localInputNow();$('fuelNote').value='';$('fuelAddress').value='';$('fuelFull').checked=true;$('fuelStation').value=DATA.latest_fuel?.station||'';
 $('stations').innerHTML=(DATA.recent_stations||[]).map(s=>'<option value="'+escAttr(s)+'">').join('');
 $('stationResults').innerHTML='';$('googleAttrib').style.display='none';
 setLocationStatus('Tik op 📍 om tankstations in de buurt te zoeken.');
 initFuelInputs();$('fuelKeyboardNav').hidden=true;openModal('fuelModal');fitPhysicalViewport();
}
FUEL_FOCUS_ORDER.forEach(id=>$(id).addEventListener('focus',()=>{fuelSyncKeyboardNav();scheduleFuelInputReveal()}));
$('fuelStation').addEventListener('input',()=>{if(FUEL_PLACE){FUEL_PLACE=null;$('fuelAddress').value='';PLACE_RESULTS=[];$('stationResults').innerHTML='';$('googleAttrib').style.display='none';setLocationStatus(FUEL_LOCATION?'GPS-locatie blijft opgeslagen; tankstation wordt handmatig ingevoerd.':'Tankstation wordt handmatig ingevoerd.','ok')}});
function setLocationStatus(msg,kind=''){$('locationStatus').textContent=msg;$('locationStatus').className='location-status '+kind}
function browserLocation(){return new Promise((resolve,reject)=>{if(!navigator.geolocation)return reject(new Error('Browser-GPS wordt hier niet ondersteund.'));navigator.geolocation.getCurrentPosition(p=>resolve({latitude:p.coords.latitude,longitude:p.coords.longitude,accuracy:p.coords.accuracy,source:'browser'}),e=>reject(new Error(e.message||'Locatie niet beschikbaar.')),{enableHighAccuracy:true,timeout:9000,maximumAge:30000})})}
function savedLocationFallback(){if(DATA?.settings&&Object.prototype.hasOwnProperty.call(DATA.settings,'location_fallback_entity'))return DATA.settings.location_fallback_entity||'';try{return localStorage.getItem('rit_tank_location_entity')||''}catch(e){return ''}}
async function migrateLocationFallback(){if(Object.prototype.hasOwnProperty.call(DATA.settings,'location_fallback_entity'))return;let value=savedLocationFallback();if(!value)return;try{await api('api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({location_fallback_entity:value})});DATA.settings.location_fallback_entity=value}catch(e){/* Retry on next load; preserve local selection. */}}
async function resolveLocation(){try{return await browserLocation()}catch(first){let entity=savedLocationFallback();if(!entity)throw new Error('GPS kon niet worden gebruikt. Kies in ⚙️ een Home Assistant locatie-fallback.');let d=await api(`api/location/entity?entity_id=${encodeURIComponent(entity)}`);return d}}
async function findStations(){setLocationStatus('📍 Huidige locatie bepalen...');$('stationResults').innerHTML='';$('googleAttrib').style.display='none';try{let loc=await resolveLocation();FUEL_LOCATION=loc;setLocationStatus(`Locatie gevonden${loc.accuracy?` · ±${Math.round(loc.accuracy)} m`:''}. Tankstations zoeken...`,'ok');let r=await api('api/places/nearby',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({latitude:loc.latitude,longitude:loc.longitude})});PLACE_RESULTS=r.places||[];renderPlaceChoices();setLocationStatus(`${PLACE_RESULTS.length} tankstation${PLACE_RESULTS.length===1?'':'s'} gevonden binnen ${r.radius_m} m.`,'ok')}catch(e){setLocationStatus(e.message,'err');toast(e.message,true)}}
function renderPlaceChoices(){let box=$('stationResults');box.innerHTML='';PLACE_RESULTS.forEach((p,i)=>{let b=document.createElement('button');b.type='button';b.className='station-choice';b.onclick=()=>selectPlace(i);let dist=p.distance_m==null?'':` · ${p.distance_m<1000?p.distance_m+' m':fmt(p.distance_m/1000,1)+' km'}`;b.innerHTML=`<b>${esc(p.name)}${dist}</b><small>${esc(p.address||'')}</small>`;box.appendChild(b)});$('googleAttrib').style.display=PLACE_RESULTS.length?'block':'none'}
function selectPlace(i){let p=PLACE_RESULTS[i];if(!p)return;FUEL_PLACE=p;$('fuelStation').value=p.name;$('fuelAddress').value=p.address||'';$('stationResults').innerHTML='';$('googleAttrib').style.display='block';setLocationStatus(`✓ ${p.name} geselecteerd`,'ok');}
let FUEL_CONFLICT_PAYLOAD=null;
function clearFuelConflictWarning(){FUEL_CONFLICT_PAYLOAD=null;let panel=$('fuelConflictWarning');if(panel)panel.hidden=true}
function showFuelConflictWarning(error,payload){
 let conflicts=error.conflicts||[],panel=$('fuelConflictWarning');
 $('fuelConflictDetails').innerHTML=conflicts.map(c=>{
   let date=new Date(c.created_at),when=Number.isNaN(date.getTime())?String(c.created_at):date.toLocaleString('nl-NL',{dateStyle:'medium',timeStyle:'short'});
   let label=c.type==='fuel'?'tankbeurt':'kilometerregistratie';
   return `<li><b>${esc(c.direction==='eerdere'?'Eerdere':'Latere')} ${label}</b> op ${esc(when)}: <b>${fmt(c.odometer,0)} km</b> (${esc(c.message)})</li>`;
 }).join('');
 FUEL_CONFLICT_PAYLOAD={...payload,conflict_confirmation_key:error.confirmation_key};
 panel.hidden=false;
}
async function submitFuel(payload){
 const draft=fuelDraft;
 if(!draft || draft.saving || draft.processing)return;
 draft.saving=true;
 $('fuelSaveButton').disabled=true;
 payload.submission=draft.token;
 payload.receipt_data_url=draft.photo;
 try{
  let result=await api('api/fuel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  draft.saving=false;
  rememberFuelPrice(payload.price_per_liter);clearFuelConflictWarning();closeModal('fuelModal');
  toast(`Tankbeurt opgeslagen · ${money(result.cost)}${result.kilometer_conflict?' · ⚠️ kilometerconflict':''}${result.receipt?' · bon bewaard':''}`);
  reloadData();
 }catch(error){
  if(error.code==='FUEL_KILOMETER_CONFLICT'&&Array.isArray(error.conflicts)&&error.conflicts.length&&error.confirmation_key){
   showFuelConflictWarning(error,payload);return;
  }
  toast(error.message,true);
 } finally {
  draft.saving=false;
  if(draft===fuelDraft) $('fuelSaveButton').disabled=false;
 }
}
async function saveFuel(){
 if(!fuelDraft || fuelDraft.processing || fuelDraft.saving)return;
 if(!fuelDraft.photo){$('needReceipt').showModal();return}
 clearFuelConflictWarning();
 const odo=fuelNumber('odometer'),lc=fuelNumber('liters'),pm=fuelNumber('price'),date=$('fuelDate').value;
 let error='';
 if(!FUEL_DIGITS.odometer||!Number.isSafeInteger(odo)||odo<0||odo>999999)error='Vul een geldige gehele kilometerstand in.';
 else if(!lc||lc>25000)error='Vul een geldig aantal liters in (0,01 t/m 250,00).';
 else if(!pm||pm>10000)error='Vul een geldige literprijs in (0,001 t/m 10,000).';
 else if(!date||Number.isNaN(new Date(date).getTime()))error='Kies een geldige datum en tijd.';
 if(error){$('fuelInputError').textContent=error;toast(error,true);return}
 $('fuelInputError').textContent='';
 const v=fuelValues(),payload={
  odometer:odo,created_at:date,liters:v.liters,price_per_liter:v.price,
  station:$('fuelStation').value,place_id:FUEL_PLACE?.place_id||'',
  fuel_address:$('fuelAddress').value.trim(),
  latitude:FUEL_LOCATION?.latitude??null,longitude:FUEL_LOCATION?.longitude??null,
  location_accuracy:FUEL_LOCATION?.accuracy??null,location_source:FUEL_LOCATION?.source||'',
  full_tank:$('fuelFull').checked,note:$('fuelNote').value
 };
 await submitFuel(payload)
}
async function saveFuelConfirmed(){
 if(!FUEL_CONFLICT_PAYLOAD)return;
 let payload={...FUEL_CONFLICT_PAYLOAD,confirm_kilometer_conflict:true};
 clearFuelConflictWarning();
 await submitFuel(payload);
}

function openKm(){$('kmDate').value=localInputNow();$('kmNote').value='';initOdometerWheel('km',DATA.current_odometer??0);openModal('kmModal');setTimeout(()=>guideTo('kmStepOdo',0),80)}
async function saveKm(){let payload={odometer:$('kmOdo').value,created_at:$('kmDate').value,note:$('kmNote').value};try{await api('api/odometer',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});closeModal('kmModal');toast('Kilometerstand opgeslagen');reloadData()}catch(e){toast(e.message,true)}}
function placeIcon(cat){return {home:'🏠',school:'🏫',work:'🏢',client:'🤝',family:'👨‍👩‍👧',private:'❤️',other:'📍'}[cat]||'📍'}
function placeRuleLabel(v){return v==='business'?'Zakelijk':v==='private'?'Privé':'vragen'}
async function openKnownPlaces(){renderKnownPlaces();openModal('knownPlacesModal')}
function renderKnownPlaces(){let arr=DATA?.business?.known_places||[],box=$('knownPlacesList');box.innerHTML='';if(!arr.length){box.innerHTML='<div class="empty">Nog geen bekende plekken. Voeg bijvoorbeeld Thuis en School toe.</div>';return}arr.forEach(p=>{let r=document.createElement('div');r.className='known-row';let zone=p.ha_zone_error?`<span class="assistant-zone-err"> · HA-zone fout</span>`:p.ha_zone_id?`<span class="assistant-zone-ok"> · HA-zone ✓</span>`:'',address=p.address?esc(p.address):'Adres nog niet opgeslagen';r.innerHTML=`<div class="known-icon">${placeIcon(p.category)}</div><div><b>${esc(p.name)}</b><small class="known-address">${address}</small><small>Bij aankomst: ${placeRuleLabel(p.arrival_trip_type)} · vanaf hier naar onbekend: ${placeRuleLabel(p.unknown_departure_trip_type)} · ${p.radius_m} m${zone}</small></div><div class="known-actions"><button onclick="editKnownPlace(${p.id})">✏️</button><button onclick="removeKnownPlace(${p.id})">🗑️</button></div>`;box.appendChild(r)})}
function resetKnownPlaceLocation(){KNOWN_EDIT_LOCATION=null;$('knownAddressChoices').innerHTML='';$('knownAddressResults').innerHTML='';$('knownAddressSearch').hidden=true;$('knownAddressQuery').value='';$('knownGpsOnly').hidden=true}
function newKnownPlace(){closeModal('knownPlacesModal');$('knownId').value='';$('knownName').value='';$('knownCategory').value='other';$('knownArrival').value='ask';$('knownDepart').value='ask';$('knownRadius').value=180;$('knownRadiusVal').textContent='180 m';$('knownLat').value='';$('knownLon').value='';$('knownAddressPreview').textContent='';$('knownCoord').textContent='Locatie nog niet vastgelegd';$('knownEditTitle').textContent='📌 Nieuwe bekende plek';resetKnownPlaceLocation();openModal('knownPlaceEditModal')}
function knownPlaceLocationLabel(candidate){return candidate.address||candidate.name||'Geselecteerd adres'}
function selectKnownPlaceLocation(candidate){let lat=Number(candidate?.latitude),lon=Number(candidate?.longitude);if(!Number.isFinite(lat)||!Number.isFinite(lon)){toast('Dit adres heeft geen geldige coördinaten.',true);return}KNOWN_EDIT_LOCATION={latitude:lat,longitude:lon,address:knownPlaceLocationLabel(candidate)};$('knownLat').value=lat;$('knownLon').value=lon;$('knownAddressPreview').textContent=`Gekozen adres: ${KNOWN_EDIT_LOCATION.address}`;$('knownCoord').textContent=`Coördinaten: ${fmt(lat,5)} · ${fmt(lon,5)}`;$('knownAddressChoices').innerHTML='';$('knownAddressResults').innerHTML='';$('knownGpsOnly').hidden=true}
function renderKnownPlaceCandidates(target,candidates){let box=$(target);box.innerHTML='';(candidates||[]).slice(0,10).forEach(candidate=>{let button=document.createElement('button');button.type='button';button.className='known-row';button.innerHTML=`<b>○ ${esc(knownPlaceLocationLabel(candidate))}</b>${candidate.distance_m!=null?`<small>${Math.round(candidate.distance_m)} m</small>`:''}`;button.onclick=()=>selectKnownPlaceLocation(candidate);box.appendChild(button)})}
async function useKnownPlaceCurrentLocation(){let loc;try{toast('Huidige locatie bepalen...');loc=await resolveLocation()}catch(e){$('knownAddressChoices').innerHTML='<div class="empty">Huidige locatie kon niet worden opgehaald.</div>';toast('Huidige locatie kon niet worden opgehaald.',true);return}KNOWN_EDIT_LOCATION={latitude:loc.latitude,longitude:loc.longitude,address:''};$('knownCoord').textContent=`Huidige positie: ${fmt(loc.latitude,5)} · ${fmt(loc.longitude,5)}${loc.accuracy?` · ±${Math.round(loc.accuracy)} m`:''}`;try{let result=await api('api/location/addresses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({latitude:loc.latitude,longitude:loc.longitude})});let candidates=(result.addresses||[]).slice(0,10);renderKnownPlaceCandidates('knownAddressChoices',candidates);if(!candidates.length)$('knownAddressChoices').innerHTML='<div class="empty">Geen passend adres gevonden. Zoek handmatig of kies bewust de GPS-positie.</div>';$('knownGpsOnly').hidden=false}catch(e){$('knownAddressChoices').innerHTML='<div class="empty">Adreskandidaten konden niet worden opgehaald. Zoek handmatig of kies bewust de GPS-positie.</div>';$('knownGpsOnly').hidden=false}}
function showKnownPlaceAddressSearch(){$('knownAddressSearch').hidden=false;$('knownAddressQuery').focus()}
async function searchKnownPlaceAddress(){let query=$('knownAddressQuery').value.trim();if(!query){toast('Vul straat, huisnummer en plaats in.',true);return}try{let result=await api('api/places/search-address',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query})});renderKnownPlaceCandidates('knownAddressResults',result.places||[])}catch(e){toast(e.message,true)}}
function useKnownPlaceGpsOnly(){let lat=Number(KNOWN_EDIT_LOCATION?.latitude),lon=Number(KNOWN_EDIT_LOCATION?.longitude);if(!Number.isFinite(lat)||!Number.isFinite(lon)){toast('Huidige GPS-positie is niet geldig. Bepaal eerst je huidige locatie.',true);return}KNOWN_EDIT_LOCATION={latitude:lat,longitude:lon,address:''};$('knownLat').value=lat;$('knownLon').value=lon;$('knownAddressPreview').textContent='Alleen GPS-positie gekozen';$('knownCoord').textContent=`GPS-positie: ${fmt(lat,5)} · ${fmt(lon,5)}`;$('knownAddressChoices').innerHTML='';$('knownAddressResults').innerHTML='';$('knownGpsOnly').hidden=true}
async function editKnownPlace(id){let p=(DATA?.business?.known_places||[]).find(x=>Number(x.id)===Number(id));if(!p)return;$('knownId').value=p.id;$('knownName').value=p.name||'';$('knownCategory').value=p.category||'other';$('knownArrival').value=p.arrival_trip_type||'ask';$('knownDepart').value=p.unknown_departure_trip_type||'ask';$('knownRadius').value=p.radius_m||180;$('knownRadiusVal').textContent=(p.radius_m||180)+' m';$('knownLat').value=p.latitude;$('knownLon').value=p.longitude;$('knownAddressPreview').textContent=p.address||'Adres nog niet opgeslagen';$('knownCoord').textContent=`Coördinaten: ${fmt(p.latitude,5)} · ${fmt(p.longitude,5)}`;KNOWN_EDIT_LOCATION={latitude:p.latitude,longitude:p.longitude,address:p.address||''};$('knownAddressChoices').innerHTML='';$('knownAddressResults').innerHTML='';$('knownAddressSearch').hidden=true;$('knownAddressQuery').value='';$('knownGpsOnly').hidden=true;$('knownEditTitle').textContent='📌 '+p.name;closeModal('knownPlacesModal');openModal('knownPlaceEditModal');if(!p.address){try{let result=await api('api/location/addresses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({latitude:p.latitude,longitude:p.longitude})});let candidate=(result.addresses||[])[0];if(candidate){renderKnownPlaceCandidates('knownAddressChoices',[candidate]);$('knownAddressChoices').insertAdjacentHTML('afterbegin','<div class="empty">Voorstel gevonden (nog niet opgeslagen) — tik erop om te gebruiken:</div>')}}catch(e){console.warn('Adresvoorstel niet beschikbaar',e)}}}
async function saveKnownPlace(){let id=$('knownId').value,payload={name:$('knownName').value,category:$('knownCategory').value,arrival_trip_type:$('knownArrival').value,unknown_departure_trip_type:$('knownDepart').value,radius_m:$('knownRadius').value,latitude:$('knownLat').value,longitude:$('knownLon').value,address:KNOWN_EDIT_LOCATION?.address||''};try{await api(id?`api/known-places/${id}`:'api/known-places',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});closeModal('knownPlaceEditModal');toast('Bekende plek opgeslagen');await reloadData();openKnownPlaces()}catch(e){toast(e.message,true)}}
async function removeKnownPlace(id){if(!confirm('Deze bekende plek verwijderen? Bestaande ritten blijven bewaard.'))return;try{await api(`api/known-places/${id}`,{method:'DELETE'});toast('Bekende plek verwijderd');await reloadData();renderKnownPlaces()}catch(e){toast(e.message,true)}}

async function loadLocationEntities(){let sel=$('setLocationEntity'),asel=$('setAssistantLocation'),saved=savedLocationFallback(),asaved=DATA?.settings?.assistant_location_entity||'';sel.innerHTML='<option value="">Geen — alleen GPS van browser</option>';asel.innerHTML='<option value="">Kies person/device_tracker</option>';let entities=[];try{entities=(await api('api/location/entities')).entities||[]}catch(e){toast('Locatielijst niet beschikbaar; opgeslagen keuzes blijven behouden.',true)}for(let [target,value] of [[sel,saved],[asel,asaved]]){for(let x of entities){let o=document.createElement('option');o.value=x.entity_id;o.textContent=`${x.name} (${x.entity_id})`;target.appendChild(o)}if(value&&!entities.some(x=>x.entity_id===value)){let o=document.createElement('option');o.value=value;o.textContent=value+' (opgeslagen; nu niet beschikbaar)';target.appendChild(o)}target.value=value}}
async function loadNotifyServices(){let sel=$('setAssistantNotify'),saved=DATA?.settings?.assistant_notify_service||'';sel.innerHTML='<option value="">Kies mobiele meldingsservice</option>';try{let r=await api('api/notify/services');(r.services||[]).forEach(x=>{let o=document.createElement('option');o.value=x.service;o.textContent=`${x.name} (${x.service})`;sel.appendChild(o)});sel.value=saved}catch(e){let o=document.createElement('option');o.textContent='Meldingsservices niet beschikbaar';o.disabled=true;sel.appendChild(o)}}
async function openSettings(){$('administrationStatus').textContent=`Gereden sinds start administratie: ${fmt(DATA.administration_km||0,1)} km · Actuele kilometerstand auto: ${DATA.current_odometer==null?'—':fmt(DATA.current_odometer,1)} km`;$('setKmRate').value=String(DATA.settings.km_reimbursement_rate??'0.25').replace('.',',');$('setVehicle').value=DATA.settings.vehicle_name;$('setFuel').value=DATA.settings.fuel_type;$('setTankCapacity').value=String(DATA.settings.tank_capacity_l||'').replace('.',',');$('setCurrency').value=DATA.settings.currency;$('setDriver').value=DATA.settings.driver_name||'';$('setCompany').value=DATA.settings.company_name||'';$('setMake').value=DATA.settings.vehicle_make||'';$('setModel').value=DATA.settings.vehicle_model||'';$('setPlate').value=DATA.settings.license_plate||'';$('setPeriodFrom').value=DATA.settings.vehicle_period_from||'';$('setPeriodTo').value=DATA.settings.vehicle_period_to||'';$('setInitial').value=DATA.current_odometer??'';$('initialWrap').style.display=DATA.has_events?'none':'block';$('setAssistantEnabled').checked=String(DATA.settings.assistant_enabled||'0')==='1';$('setAssistantSyncZones').checked=String(DATA.settings.assistant_sync_zones||'1')!=='0';$('setAssistantUnknown').checked=String(DATA.settings.assistant_unknown_stops||'1')!=='0';$('setAssistantStopMin').value=DATA.settings.assistant_unknown_stop_minutes||4;$('setAssistantFastStop').value=DATA.settings.assistant_fast_stop_seconds||30;$('setAssistantMinTrip').value=DATA.settings.assistant_min_trip_m||500;$('setDistanceLearning').checked=String(DATA.settings.distance_learning_enabled||'1')==='1';let calibration=DATA.business?.calibration||{};$('calibrationStatus').textContent=`${calibration.samples||0} gecontroleerde trajecten · ${calibration.ready?'correctie '+((calibration.factor-1)*100).toFixed(1)+'%':'nog geen stabiele correctie (minimaal 5 trajecten)'}`;let ar=DATA.business?.assistant?.runtime||{},ac=DATA.business?.assistant?.config||{},bs=DATA.app?.backup||{};renderDaily(bs);refreshDaily();$('backupStatusText').textContent=!bs.enabled?'Back-up staat uit in de add-onconfiguratie.':!bs.configured?'Vul Drive-map, Google-inloggegevens en een back-upwachtwoord van minimaal 12 tekens in.':bs.last_error?`Laatste fout: ${bs.last_error}`:bs.last_ok_at?`Laatste back-up: ${bs.last_ok_at} · ${bs.last_file}`:`Gereed · dagelijks vanaf ${String(bs.hour).padStart(2,'0')}:00 · ${bs.retention_days===0?'onbeperkt bewaren':bs.retention_days+' dagen bewaren'}.`;$('techStatus').innerHTML=`Google Places + ritlocaties: <b class="${DATA.app.places_enabled?'badge-ok':'badge-off'}">${DATA.app.places_enabled?'API-key actief':'API-key ontbreekt'}</b><br>Voor zakelijke adressen ook Geocoding API inschakelen.<br>Zoekradius: ${DATA.app.places_radius_m} m · maximaal ${DATA.app.places_max_results} resultaten<br>Bekende plekken: ${(DATA.business?.known_places||[]).length}<br>Ritassistent WebSocket: <b class="${ar.ws_connected?'badge-ok':'badge-off'}">${ar.ws_connected?'verbonden':'niet verbonden'}</b>${ar.last_error?`<br>Laatste melding: ${esc(ar.last_error)}`:''}<br>PWA: <b class="${PWA_WORKER_READY?'badge-ok':'badge-off'}">${isStandalone()?'geïnstalleerd':PWA_WORKER_READY?'offline gereed':'HTTPS vereist'}</b><br>Versie ${DATA.app.version}`;updatePwaInstallUi();await loadLocationEntities();await loadNotifyServices();openModal('settingsModal')}
let ADMIN_RESET_TOKEN='',ADMIN_RESET_BUSY=false;
function resetOdometerValue(){
  let value=$('resetOdometer').value.trim();
  if(/^\d{1,3}(?:\.\d{3})+$/.test(value))value=value.replace(/\./g,'');
  if(!/^\d+(?:[.,]0)?$/.test(value))return null;
  let n=Number(value.replace(',','.'));return Number.isFinite(n)&&n>=0&&n<=999999?n:null;
}
function updateAdministrationReset(){
  let confirmed=$('resetConfirmation').value==='RESET',baseline=resetOdometerValue();
  $('resetOdometerStep').hidden=!confirmed;
  $('resetFinalButton').disabled=ADMIN_RESET_BUSY||!ADMIN_RESET_TOKEN||!confirmed||baseline===null;
  $('resetBaselinePreview').textContent=baseline===null?'':`Actuele kilometerstand auto: ${fmt(baseline,1)} km · Gereden sinds start administratie: 0 km`;
}
async function openAdministrationReset(){
  ADMIN_RESET_TOKEN='';$('resetConfirmation').value='';$('resetOdometer').value='';$('resetError').textContent='';
  closeModal('settingsModal');openModal('administrationResetModal');updateAdministrationReset();$('resetConfirmation').focus();
  try{let result=await api('api/administration/reset-token');if($('administrationResetModal').classList.contains('show')){ADMIN_RESET_TOKEN=result.token;updateAdministrationReset()}}
  catch(e){$('resetError').textContent=e.message}
}
function cancelAdministrationReset(){
  closeModal('administrationResetModal');ADMIN_RESET_TOKEN='';$('resetConfirmation').value='';$('resetOdometer').value='';
}
async function submitAdministrationReset(){
  updateAdministrationReset();if($('resetFinalButton').disabled)return;
  ADMIN_RESET_BUSY=true;updateAdministrationReset();
  try{
    await api('api/administration/reset',{method:'POST',headers:{'Content-Type':'application/json','X-Reset-Token':ADMIN_RESET_TOKEN},body:JSON.stringify({confirmation:$('resetConfirmation').value,odometer:$('resetOdometer').value})});
    // Discard previews, forms and in-flight UI state together after a successful reset.
    location.reload();
  }catch(e){$('resetError').textContent=e.message}
  finally{ADMIN_RESET_BUSY=false;updateAdministrationReset()}
}
async function saveSettings(){let payload={km_reimbursement_rate:$('setKmRate').value,location_fallback_entity:$('setLocationEntity').value||'',distance_learning_enabled:$('setDistanceLearning').checked?'1':'0',vehicle_name:$('setVehicle').value,fuel_type:$('setFuel').value,tank_capacity_l:$('setTankCapacity').value,currency:$('setCurrency').value,driver_name:$('setDriver').value,company_name:$('setCompany').value,vehicle_make:$('setMake').value,vehicle_model:$('setModel').value,license_plate:$('setPlate').value,vehicle_period_from:$('setPeriodFrom').value,vehicle_period_to:$('setPeriodTo').value,initial_odometer:$('setInitial').value,assistant_enabled:$('setAssistantEnabled').checked?'1':'0',assistant_location_entity:$('setAssistantLocation').value||'',assistant_notify_service:$('setAssistantNotify').value||'',assistant_sync_zones:$('setAssistantSyncZones').checked?'1':'0',assistant_unknown_stops:$('setAssistantUnknown').checked?'1':'0',assistant_unknown_stop_minutes:$('setAssistantStopMin').value||4,assistant_fast_stop_seconds:$('setAssistantFastStop').value||30,assistant_check_seconds:'10',assistant_min_trip_m:$('setAssistantMinTrip').value||500};try{await api('api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});closeModal('settingsModal');toast('Instellingen opgeslagen');reloadData()}catch(e){toast(e.message,true)}}
let dailyTimer, dailyRequest=0;
function renderDaily(bs){
  const job=bs.daily_job||{};
  $('dailyStatus').textContent=(bs.daily_ready?'● ':'')+bs.daily_status;
  $('dailyStatus').style.color=bs.daily_ready?'#b8dc76':'';
  $('dailyLast').textContent='Laatste geslaagde back-up: '+bs.daily_last;
  $('dailyNext').textContent='Volgende controle: '+bs.daily_next;
  $('dailyFolder').style.display=bs.daily_url?'block':'none';
  $('dailyFolder').href=bs.daily_url||'';
  $('dailyToday').disabled=$('dailyMissing').disabled=!bs.daily_ready||!!job.busy;
  $('dailyResult').textContent=job.message||'';
  if(bs.daily_error&&!job.busy&&!job.message?.includes('mislukt'))$('dailyResult').textContent+=' Eerdere upload mislukt. Probeer die actie opnieuw.';
}
async function refreshDaily(mode){
  clearTimeout(dailyTimer);
  const request=++dailyRequest;
  try{
    const bs=await api('api/backup/daily',mode?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})}:{});
    if(request!==dailyRequest)return;
    DATA.app.backup=bs;
    renderDaily(bs);
    if(bs.daily_job.busy)dailyTimer=setTimeout(()=>refreshDaily(),1500);
  }catch(e){
    if(request!==dailyRequest)return;
    renderDaily(DATA.app.backup);
    $('dailyResult').textContent=e.message+' Open Instellingen opnieuw om de status te controleren.';
  }
}
function runDaily(mode){
  if(mode==='missing'&&!confirm('Ontbrekende CSV- en PDF-bestanden van alle eerdere dagen aanvullen in Google Drive? Ook privéritten worden opgeslagen.'))return;
  $('dailyToday').disabled=$('dailyMissing').disabled=true;
  $('dailyResult').textContent='Drive controleren…';
  refreshDaily(mode);
}
async function runBackupNow(){toast('Versleutelde Drive-back-up maken…');try{let r=await api('api/backup/run',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});toast(`Back-up gemaakt · ${r.last_file}`);await reloadData();openSettings()}catch(e){toast(e.message,true)}}
async function loadDiagnosticLog(){try{let report=await api('api/assistant/diagnostics');$('diagnosticText').value=JSON.stringify(report,null,2);$('diagnosticStatus').textContent=`Opgehaald: ${report.generated_at} · ${report.events.length} gebeurtenissen. Je kunt nu kopiëren of downloaden.`}catch(e){$('diagnosticStatus').textContent='Ophalen mislukt. Controleer je verbinding en probeer opnieuw.'}}
async function copyDiagnosticLog(){let el=$('diagnosticText');if(!el.value){toast('Klik eerst op Log ophalen / vernieuwen',true);return}try{await navigator.clipboard.writeText(el.value);$('diagnosticStatus').textContent='Log gekopieerd. Je kunt hem nu in het gesprek plakken.'}catch(e){el.focus();el.select();el.setSelectionRange(0,el.value.length);$('diagnosticStatus').textContent='Automatisch kopiëren lukt niet. Kopieer de geselecteerde tekst of kies Download log.'}}
function downloadDiagnosticLog(){let value=$('diagnosticText').value;if(!value){toast('Klik eerst op Log ophalen / vernieuwen',true);return}let url=URL.createObjectURL(new Blob([value],{type:'text/plain;charset=utf-8'})),a=document.createElement('a');a.href=url;a.download='rit-tank-diagnose-'+new Date().toISOString().replace(/[:.]/g,'-')+'.txt';document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000)}
async function testAssistantNotification(){try{await api('api/assistant/test-notification',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});toast('Testmelding verzonden')}catch(e){toast(e.message,true)}}
async function syncAssistantZones(){try{toast('Home Assistant-zones synchroniseren...');let r=await api('api/assistant/sync-zones',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});toast(`Zones klaar · ${r.ok||0} goed${r.failed?` · ${r.failed} fout`:''}`);reloadData()}catch(e){toast(e.message,true)}}
// Begeleide invoer: actieve sectie volgt wat je aanraakt, zonder onverwacht te springen tijdens scrollen.
[['kmDate','kmStepRest'],['kmNote','kmStepRest'],['tripDate','tripStepLocation'],['tripStopNote','tripStepLocation']].forEach(([input,section])=>{let el=$(input);if(el){el.addEventListener('focus',()=>guideTo(section,0))}});
initPwa();
loadAuthStatus();
reloadData();
let AUTO_REFRESH_BUSY=false;
let STOP_PROMPT_BUSY=false,STOP_PROMPT_TRIP=null;
const SEEN_STOP_PROMPTS=new Set();
async function checkStopPrompt(){
  if(document.hidden||STOP_PROMPT_BUSY||document.querySelector('.modal.show'))return;
  STOP_PROMPT_BUSY=true;
  try{
    let result=await api('api/business/odometer-suggestion'),prompt=result.stop_prompt;
    if(document.hidden||document.querySelector('.modal.show')||!prompt||!result.active||SEEN_STOP_PROMPTS.has(prompt.id))return;
    if(Date.now()-Date.parse(prompt.created_at)>120000)return;
    SEEN_STOP_PROMPTS.add(prompt.id);STOP_PROMPT_TRIP=prompt.trip_id;
    $('stopPromptAddress').textContent=prompt.address||prompt.province;
    openModal('stopPromptModal');
  }catch(e){/* Tijdelijke netwerkfouten onderbreken geen invoer. */}
  finally{STOP_PROMPT_BUSY=false}
}
async function finishFromStopPrompt(){
  try{
    let current=await api('api/business/odometer-suggestion');
    if(!current.active||current.trip_id!==STOP_PROMPT_TRIP){closeModal('stopPromptModal');toast('Deze rit is niet meer actief.');return}
    closeModal('stopPromptModal');await reloadData();openTripPoint('finish');
  }catch(e){toast(e.message,true)}
}
setInterval(checkStopPrompt,2000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)checkStopPrompt()});
async function refreshVisibleDashboard(){if(document.hidden||AUTO_REFRESH_BUSY||document.querySelector('.modal.show'))return;AUTO_REFRESH_BUSY=true;try{await reloadData()}finally{AUTO_REFRESH_BUSY=false}}
setInterval(refreshVisibleDashboard,30000);
let LIVE_TRIP_REFRESH_BUSY=false;
async function refreshActiveTripLiveStatus(){if(document.hidden||LIVE_TRIP_REFRESH_BUSY||document.querySelector('.modal.show')||!DATA?.business?.active_trip||!$('bizHero')?.classList.contains('active-trip'))return;LIVE_TRIP_REFRESH_BUSY=true;try{let status=await api('api/business/odometer-suggestion');if(!status.active)return;let tracked=$('liveTripTrackedKm'),base=$('liveTripBaseOdometer'),suggested=$('liveTripSuggestedOdometer'),warning=$('liveTripWarning');if(tracked)tracked.textContent=fmt(status.tracked_km||0,1)+' km';if(base)base.textContent=status.base_odometer!=null?fmt(status.base_odometer,0)+' km':'—';if(suggested)suggested.textContent=status.suggested_odometer!=null?fmt(status.suggested_odometer,0)+' km':'—';if(warning)warning.innerHTML=status.suggestion_reliable===false&&status.distance_warning?`<br>⚠️ ${esc(status.distance_warning)}`:''}catch(e){console.warn('Live ritstatus vernieuwen mislukt',e)}finally{LIVE_TRIP_REFRESH_BUSY=false}}
setInterval(refreshActiveTripLiveStatus,5000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden){refreshVisibleDashboard();refreshActiveTripLiveStatus()}});
</script>
<script src="receipt-scanner.js"></script>
<script src="receipt-archive.js"></script>
<script src="oil-history.js"></script>
</body></html>'''
# Refresh the external JS even under a still-active older PWA worker.
APP_HTML = APP_HTML.replace('<script src="receipt-archive.js"></script>',
                            f'<script src="receipt-archive.js?v={APP_VERSION}"></script>')
APP_HTML = APP_HTML.replace('<script src="oil-history.js"></script>',
                            f'<script src="oil-history.js?v={APP_VERSION}"></script>')
APP_HTML = APP_HTML.replace('<script src="receipt-scanner.js"></script>',
                            f'<script src="receipt-scanner.js?v={APP_VERSION}"></script>')


class Handler(BaseHTTPRequestHandler):
    server_version = f'RitTank/{APP_VERSION}'

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {self.client_address[0]} {fmt % args}")

    def _path(self) -> tuple[str, dict[str, list[str]]]:
        u = urlparse(self.path)
        return u.path, parse_qs(u.query)

    def _is_ingress(self) -> bool:
        # Home Assistant Supervisor proxies add-on Ingress from this fixed address.
        return self.client_address[0] == '172.30.32.2' and bool(self.headers.get('X-Ingress-Path'))

    def _is_secure(self) -> bool:
        if self._is_ingress():
            return True
        forwarded_proto = str(self.headers.get('X-Forwarded-Proto') or '').split(',', 1)[0].strip().lower()
        forwarded = str(self.headers.get('Forwarded') or '').lower()
        return forwarded_proto == 'https' or bool(re.search(r'(?:^|;)\s*proto=https(?:;|$)', forwarded))

    def _valid_session(self) -> bool:
        cfg = standalone_config()
        token = cookie_value(self.headers.get('Cookie', ''), SESSION_COOKIE)
        return bool(cfg['ready'] and token and verify_session_token(token, cfg['password']))

    def _same_origin(self) -> bool:
        if self._is_ingress():
            return True
        origin = str(self.headers.get('Origin') or '').strip()
        if not origin:
            return False
        parsed = urlparse(origin)
        host = str(self.headers.get('X-Forwarded-Host') or self.headers.get('Host') or '').split(',', 1)[0].strip().lower()
        return parsed.scheme.lower() == 'https' and parsed.netloc.lower() == host

    def _send_html(self, data: bytes, status: int = 200) -> None:
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        self.send_header('Permissions-Policy', 'geolocation=(self), camera=(self), microphone=()')
        self.send_header('Content-Security-Policy', "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'")
        if self._is_secure():
            self.send_header('Strict-Transport-Security', 'max-age=31536000')
        self.end_headers()
        self.wfile.write(data)

    def _authorize_api(self) -> bool:
        if self._is_ingress():
            return True
        cfg = standalone_config()
        if not self._is_secure():
            json_response(self, {'error': 'De zelfstandige app is alleen via HTTPS beschikbaar.'}, 426)
            return False
        if not cfg['ready']:
            json_response(self, {'error': 'De zelfstandige modus is nog niet geconfigureerd.'}, 503)
            return False
        if not self._valid_session():
            json_response(self, {'error': 'Log opnieuw in.'}, 401)
            return False
        return True

    def _authorize_mutation(self) -> bool:
        if not self._authorize_api():
            return False
        if not self._same_origin():
            json_response(self, {'error': 'Ongeldige aanvraagbron.'}, 403)
            return False
        return True

    def _serve_root(self) -> None:
        if self._is_ingress():
            return self._send_html(APP_HTML.encode('utf-8'))
        cfg = standalone_config()
        if not cfg['ready']:
            return self._send_html(SETUP_HTML, 503)
        if not self._is_secure():
            return self._send_html(SETUP_HTML, 426)
        if not self._valid_session():
            return self._send_html(LOGIN_HTML)
        return self._send_html(APP_HTML.encode('utf-8'))

    def _auth_status(self) -> None:
        cfg = standalone_config()
        mode = 'ingress' if self._is_ingress() else 'standalone'
        authorized = self._is_ingress() or (self._is_secure() and self._valid_session())
        return json_response(self, {
            'mode': mode,
            'authorized': authorized,
            'configured': bool(cfg['ready']),
            'secure': bool(self._is_secure()),
        })

    def _login(self) -> None:
        if self._is_ingress():
            return json_response(self, {'ok': True, 'mode': 'ingress'})
        if not self._is_secure():
            return json_response(self, {'error': 'Open Rit & Tank via de HTTPS-URL.'}, 426)
        if not self._same_origin():
            return json_response(self, {'error': 'Ongeldige aanvraagbron.'}, 403)
        cfg = standalone_config()
        if not cfg['ready']:
            return json_response(self, {'error': 'De zelfstandige modus is nog niet geconfigureerd.'}, 503)
        retry_after = login_retry_after(self.client_address[0])
        if retry_after:
            return json_response(self, {'error': 'Te veel pogingen. Probeer later opnieuw.'}, 429, {'Retry-After': str(retry_after)})
        supplied = str(read_json(self).get('password') or '')
        if not hmac.compare_digest(supplied.encode('utf-8'), str(cfg['password']).encode('utf-8')):
            record_login_failure(self.client_address[0])
            return json_response(self, {'error': 'Onjuist wachtwoord.'}, 401)
        clear_login_failures(self.client_address[0])
        token = make_session_token(cfg['password'], cfg['session_days'])
        cookie = f'{SESSION_COOKIE}={token}; Path=/; Max-Age={cfg["session_days"] * 86400}; HttpOnly; Secure; SameSite=Strict'
        return json_response(self, {'ok': True}, 200, {'Set-Cookie': cookie})

    def _logout(self) -> None:
        if not self._is_ingress() and (not self._is_secure() or not self._same_origin()):
            return json_response(self, {'error': 'Ongeldige aanvraagbron.'}, 403)
        cookie = f'{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict'
        return json_response(self, {'ok': True}, 200, {'Set-Cookie': cookie})

    @administration_serialized
    def do_GET(self) -> None:
        path, q = self._path()
        if path in ('/', '', '/login'):
            return self._serve_root()
        if path == '/manifest.webmanifest':
            data = pwa_manifest()
            self.send_response(200)
            self.send_header('Content-Type', 'application/manifest+json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=3600')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/oil-history.js':
            data = Path(__file__).with_name('oil_history.js').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/receipt-archive.js':
            data = Path(__file__).with_name('receipt_archive.js').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/receipt-scanner.js':
            data = Path(__file__).with_name('receipt_scanner.js').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/service-worker.js':
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(SERVICE_WORKER)))
            self.send_header('Cache-Control', 'no-cache')
            self.end_headers()
            self.wfile.write(SERVICE_WORKER)
            return
        if path == '/captur-2014.png':
            image_path = Path(__file__).with_name('captur-2014.png')
            if not image_path.is_file():
                self.send_error(404, 'Afbeelding ontbreekt')
                return
            data = image_path.read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=3600')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/huisplan-logo.jpg':
            data = Path(__file__).with_name('huisplan-logo.jpg').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type','image/jpeg')
            self.send_header('Content-Length',str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        mi = re.fullmatch(r'/(?:huisplan-)?icon-(180|192|512)\.png', path)
        if mi:
            data = app_icon_png(int(mi.group(1)))
            self.send_response(200)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=604800, immutable')
            self.end_headers()
            self.wfile.write(data)
            return
        if path == '/health':
            return json_response(self, {'ok': True, 'version': APP_VERSION, 'pwa': True})
        if path == '/api/auth/status':
            return self._auth_status()
        if not self._authorize_api():
            return
        if path == '/api/maintenance/oil':
            with DB_LOCK, db() as con:
                return json_response(self, {'entries': oil_history.list_entries(con),
                                            'checks': oil_history.list_checks(con)})
        oil_match = re.fullmatch(r'/api/maintenance/oil/(\d+)', path)
        if oil_match:
            try:
                with DB_LOCK, db() as con:
                    return json_response(self, {'entry': oil_history.get_entry(con, int(oil_match.group(1)))})
            except oil_history.OilEntryNotFound as exc:
                return json_response(self, {'error': str(exc)}, 404)
        if path == '/api/receipt-archive':
            with DB_LOCK, db() as con:
                return json_response(self, {'receipts': receipt_archive.archive_rows(con)})
        if path == '/api/receipt-archive/export.zip':
            return self.export_receipt_archive()
        archive_id = re.fullmatch(r'/api/receipt-archive/(legacy-\d+|\d+)', path)
        if archive_id:
            return self.serve_archive_entry(archive_id.group(1),
                                            (q.get('download') or ['0'])[0] == '1')
        if path == '/api/backup/daily':
            return json_response(self, backup_status())
        if path == '/api/summary':
            period = (q.get('period') or ['month'])[0]
            finance_month = (q.get('finance_month') or [None])[0]
            return json_response(self, summary(period, finance_month))
        ms = re.fullmatch(r'/api/stats/(day|week|month|year)', path)
        if ms:
            return json_response(self, summary(ms.group(1)))
        if path == '/api/administration/reset':
            return json_response(self, {'error': 'Gebruik de bevestigingsdialoog in Instellingen.'}, 405, {'Allow': 'POST'})
        if path == '/api/administration/reset-token':
            now = time.monotonic()
            for token, (_, expires) in list(RESET_TOKENS.items()):
                if expires <= now:
                    RESET_TOKENS.pop(token, None)
            token = secrets.token_urlsafe(32)
            binding = self.headers.get('Cookie', '') + '|' + self.headers.get('X-Ingress-Path', '')
            RESET_TOKENS[token] = (binding, now + 600)
            return json_response(self, {'token': token})
        if path == '/api/settings':
            return json_response(self, get_settings())
        if path == '/api/location/entities':
            try:
                return json_response(self, {'entities': location_entities()})
            except ValueError as e:
                return json_response(self, {'error': str(e)}, 400)
        if path == '/api/location/entity':
            try:
                entity_id = (q.get('entity_id') or [''])[0]
                return json_response(self, location_from_entity(entity_id))
            except ValueError as e:
                return json_response(self, {'error': str(e)}, 400)
        if path == '/api/notify/services':
            return json_response(self, {'services': ha_notify_services()})
        if path == '/api/assistant/arrivals':
            return json_response(self, {'arrivals': assistant_arrivals(30), 'runtime': assistant_runtime_public(), 'config': assistant_config()})
        if path == '/api/assistant/diagnostics':
            return json_response(self, diagnostic_report())
        if path == '/api/business/active':
            return json_response(self, {'trip': active_business_trip(), 'odometer_suggestion': trip_distance_tracking_public()})
        if path == '/api/business/odometer-suggestion':
            return json_response(self, trip_distance_tracking_public())
        if path == '/api/places/home':
            try:
                return json_response(self, home_destination())
            except ValueError as exc:
                return json_response(self, {'error': str(exc)}, 400)
        if path == '/api/places/school':
            try:
                return json_response(self, school_destination())
            except ValueError as exc:
                return json_response(self, {'error': str(exc)}, 400)
        if path == '/api/known-places':
            return json_response(self, {'places': known_places_all()})
        if path == '/api/export.csv':
            return self.export_csv()
        if path == '/api/business/validate':
            try:
                report = business_report((q.get('period') or ['month'])[0],
                                         (q.get('year') or [None])[0], (q.get('month') or [None])[0])
                return json_response(self, business_report_validation(report))
            except ValueError as exc:
                return json_response(self, {'error': str(exc)}, 400)
        edit_match = re.fullmatch(r'/api/business/(\d+)/edit', path)
        if edit_match:
            with DB_LOCK, db() as con:
                snapshot = trips.snapshot_trip(con, int(edit_match.group(1)))
            if not snapshot:
                return json_response(self, {'error': 'Rit niet gevonden.'}, 404)
            for stop in snapshot['stops']:
                stop['report_address'] = pdf_report.report_stop_address(stop, dependencies=_report_dependencies())
                stop['edit_address'] = (stop.get('manual_label') or
                                        (stop['report_address'] if stop['report_address'] != 'Adres ontbreekt'
                                         else trip_location_details(stop, resolve=False)['address'] or ''))
            return json_response(self, snapshot)
        if path in {'/api/business.csv', '/api/business.pdf', '/api/business/pdf-preview', '/api/export/pdf'}:
            period = (q.get('period') or ['all' if path.endswith('.csv') else 'month'])[0]
            year, month = (q.get('year') or [None])[0], (q.get('month') or [None])[0]
            allow_warnings = (q.get('allow_warnings') or ['false']) == ['true']
            if path.endswith('.csv'):
                return self.export_business_csv(period, year, month, allow_warnings=allow_warnings)
            return self.export_business_pdf(period, year, month, allow_warnings=allow_warnings,
                                            preview=path.endswith('pdf-preview'))
        mr = re.fullmatch(r'/api/receipt/(\d+)', path)
        if mr:
            return self.serve_receipt(int(mr.group(1)))
        return json_response(self, {'error': 'Niet gevonden'}, 404)

    @administration_serialized
    def do_POST(self) -> None:
        path, _ = self._path()
        if path == '/api/auth/login':
            return self._login()
        if path == '/api/auth/logout':
            return self._logout()
        if not self._authorize_mutation():
            return
        if path == '/api/administration/reset':
            binding = self.headers.get('Cookie', '') + '|' + self.headers.get('X-Ingress-Path', '')
            token = self.headers.get('X-Reset-Token', '')
            saved = RESET_TOKENS.get(token)
            if (not saved or saved[0] != binding or saved[1] <= time.monotonic() or
                    self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json' or
                    self.headers.get('Sec-Fetch-Site', '') == 'cross-site'):
                return json_response(self, {'error': 'Ongeldige of verlopen bevestiging. Open de dialoog opnieuw.'}, 403)
            try:
                return json_response(self, reset_administration(read_json(self)))
            except ValueError as exc:
                return json_response(self, {'error': str(exc)}, 400)
            except Exception:
                # Never send/log raw database errors, addresses, payloads or secrets.
                return json_response(self, {'error': 'Administratie wissen mislukt. Herstart de add-on voor herstel.'}, 500)
        try:
            payload = read_json(self, 27 * 1024 * 1024
                                if (path in ('/api/receipt-archive/prepare', '/api/receipt-archive/save')
                                    or re.fullmatch(r'/api/fuel/\d+/receipt', path))
                                else 12 * 1024 * 1024)
            physical_routes = {'/api/business/start': 'start', '/api/trips/start': 'start',
                               '/api/business/stop': 'stop', '/api/trips/location': 'stop',
                               '/api/business/finish': 'finish', '/api/trips/finish': 'finish'}
            physical_arrival = re.fullmatch(r'/api/assistant/(\d+)/complete', path)
            if path in physical_routes or physical_arrival:
                if (self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json'
                        or self.headers.get('Sec-Fetch-Site', '') == 'cross-site'):
                    return json_response(self, {'error': 'Ongeldige aanvraagbron of inhoud.'}, 403)
                session = self.headers.get('X-Trip-Session', '')
                if not re.fullmatch(r'[a-zA-Z0-9_-]{20,100}', session):
                    return json_response(self, {'error': 'Open de rit opnieuw voor een veilige bevestiging.'}, 403)
                binding = hashlib.sha256((self.headers.get('Cookie', '') + '|' +
                           self.headers.get('X-Ingress-Path', '') + '|' + session).encode()).hexdigest()
                result = physical_trip_submit(payload, physical_routes.get(path, 'assistant'), binding,
                                              int(physical_arrival.group(1)) if physical_arrival else None)
                return json_response(self, result, 409 if result.get('confirmation_required') else 201)
            if path == '/api/places/nearby':
                lat = to_float(payload.get('latitude'))
                lon = to_float(payload.get('longitude'))
                if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
                    raise ValueError('Geen geldige huidige locatie ontvangen.')
                return json_response(self, {'places': google_nearby(lat, lon), 'radius_m': places_radius_m()})
            if path == '/api/places/search-address':
                query = str(payload.get('query') or '').strip()[:200]
                if not query:
                    raise ValueError('Vul een adres of zoekterm in.')
                return json_response(self, {'places': google_places_text_search(query, location=payload.get('location'))})
            if path == '/api/location/house-number':
                return json_response(self, search_street_house_number(
                    payload.get('street_context'), payload.get('house_number')))
            if path in ('/api/location/reverse', '/api/location/addresses'):
                lat = to_float(payload.get('latitude'))
                lon = to_float(payload.get('longitude'))
                if lat is None or lon is None or not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
                    raise ValueError('Geen geldige huidige locatie ontvangen.')
                return json_response(self, nearby_house_numbers(lat, lon) if path.endswith('/addresses') else google_reverse_geocode(lat, lon))
            if path == '/api/business/suggest':
                trip=active_business_trip()
                if not trip or not trip.get('stops'):
                    raise ValueError('Er is geen actieve ritregistratie.')
                lat,lon=to_float(payload.get('latitude')),to_float(payload.get('longitude'))
                if lat is None or lon is None: raise ValueError('Geen geldige locatie ontvangen.')
                last=trip['stops'][-1]
                suggestion=suggest_segment(last,float(lat),float(lon))
                # Keep payload compact and JSON-safe.
                return json_response(self, {
                    'suggested_type': suggestion.get('suggested_type') or '',
                    'reason': suggestion.get('reason') or '',
                    'confidence': suggestion.get('confidence') or 0,
                    'source': suggestion.get('source') or '',
                    'origin_place': suggestion.get('origin_place'),
                    'destination_place': suggestion.get('destination_place'),
                })
            if path == '/api/business/route-preview':
                return json_response(self, preview_business_destination(payload))
            if path == '/api/assistant/test-notification':
                diagnostic_event('test_push_aangevraagd')
                try:
                    send_assistant_test_notification()
                    diagnostic_event('test_push_geaccepteerd_door_ha')
                except Exception:
                    diagnostic_event('test_push_mislukt')
                    raise
                return json_response(self, {'ok': True})
            if path == '/api/assistant/sync-zones':
                return json_response(self, sync_all_known_place_zones())
            if path == '/api/receipt-archive/prepare':
                with DB_LOCK, db() as con:
                    return json_response(self, receipt_archive.prepare(payload.get('files'), con))
            if path == '/api/receipt-archive/save':
                reviewed = payload.get('reviewed_fields')
                if reviewed is not None and payload.get('review_confirmed') is not True:
                    return json_response(self, {
                        'error': 'Controleer en bevestig eerst de herkende bongegevens.'
                    }, 400)
                with DB_LOCK, db() as con:
                    result = receipt_archive.save(
                        con, DATA_DIR / 'receipt_archive',
                        str(payload.get('pdf_data_url') or ''),
                        str(payload.get('filename') or ''),
                        payload.get('confirm_duplicate') is True,
                        reviewed_fields=reviewed)
                if result.get('confirmation_required'):
                    return json_response(self, {
                        'error': 'Mogelijk dubbele bon. Controleer en bevestig expliciet.',
                        'code': 'RECEIPT_DUPLICATE', 'duplicates': result['duplicates']}, 409)
                return json_response(self, result, 201)
            if path == '/api/receipt/scan':
                return json_response(self, {'receipt': scan_receipt(str(payload.get('image_data_url') or ''))})
            if path == '/api/backup/pdf':
                return json_response(self, archive_pdf(payload))
            if path == '/api/backup/daily':
                return json_response(self, start_daily(payload.get('mode')))
            if path == '/api/backup/run':
                return json_response(self, run_drive_backup())
            ma = re.fullmatch(r'/api/assistant/(\d+)/confirm', path)
            if ma:
                return json_response(self, {'arrival': confirm_assistant_arrival(int(ma.group(1)), str(payload.get('trip_type') or ''), 'app')})
            mc = re.fullmatch(r'/api/assistant/(\d+)/complete', path)
            if mc:
                return json_response(self, complete_assistant_arrival(int(mc.group(1)), payload), 201)
            md = re.fullmatch(r'/api/assistant/(\d+)/correct-destination', path)
            if md:
                return json_response(self, {'arrival': correct_assistant_arrival_destination(int(md.group(1)), payload)})
            mr = re.fullmatch(r'/api/assistant/(\d+)/correct-route', path)
            if mr:
                return json_response(self, {'arrival': correct_assistant_arrival_route(int(mr.group(1)), payload)})
            mv = re.fullmatch(r'/api/assistant/(\d+)/preview-destination', path)
            if mv:
                return json_response(self, preview_assistant_arrival_destination(int(mv.group(1)), payload))
            mw = re.fullmatch(r'/api/assistant/(\d+)/preview-route', path)
            if mw:
                return json_response(self, preview_assistant_arrival_route(int(mw.group(1)), payload))
            if path == '/api/known-places':
                return json_response(self, {'place': save_known_place(payload)}, 201)
            mp=re.fullmatch(r'/api/known-places/(\d+)', path)
            if mp:
                return json_response(self, {'place': save_known_place(payload, int(mp.group(1)))})
            if path in ('/api/business/start', '/api/trips/start'):
                return json_response(self, start_business_trip(payload), 201)
            if path in ('/api/business/stop', '/api/trips/location'):
                return json_response(self, add_business_stop(payload, finish=False), 201)
            if path in ('/api/business/finish', '/api/trips/finish'):
                return json_response(self, add_business_stop(payload, finish=True), 201)
            fuel_receipt_match = re.fullmatch(r'/api/fuel/(\d+)/receipt', path)
            if fuel_receipt_match:
                return json_response(self, link_existing_fuel_receipt(
                    int(fuel_receipt_match.group(1)), payload), 201)
            oil_match = re.fullmatch(r'/api/maintenance/oil/(\d+)', path)
            if path == '/api/maintenance/oil/check':
                try:
                    with DB_LOCK, db() as con:
                        current = current_odometer(rows_events())
                        checked = oil_history.add_check(con, payload, iso_local(),
                                                        registered_odometer=current)
                    return json_response(self, {'check': checked}, 201)
                except oil_history.OilOdometerConfirmationRequired as exc:
                    return json_response(self, {'error': str(exc),
                                                 'code': 'OIL_ODOMETER_CONFIRMATION_REQUIRED'}, 409)
            if path == '/api/maintenance/oil' or oil_match:
                try:
                    with DB_LOCK, db() as con:
                        stamp = iso_local()
                        registered = current_odometer(rows_events())
                        if oil_match:
                            entry = oil_history.update_entry(con, int(oil_match.group(1)), payload, stamp,
                                                             registered_odometer=registered)
                        else:
                            entry = oil_history.create_entry(con, payload, stamp,
                                                             registered_odometer=registered)
                    return json_response(self, {'entry': entry}, 200 if oil_match else 201)
                except oil_history.OilOdometerConfirmationRequired as exc:
                    return json_response(self, {'error': str(exc),
                                                 'code': 'OIL_ODOMETER_CONFIRMATION_REQUIRED'}, 409)
                except oil_history.OilEntryNotFound as exc:
                    return json_response(self, {'error': str(exc)}, 404)
            if path == '/api/fuel':
                return json_response(self, add_fuel(payload), 201)
            if path == '/api/odometer':
                return json_response(self, add_odometer(payload), 201)
            if path == '/api/settings':
                return json_response(self, {'ok': True, 'settings': set_settings(payload)})
            if path == '/api/business/review':
                with DB_LOCK:
                    report = business_report(payload.get('period','month'),payload.get('year'),payload.get('month'))
                    validation = business_report_validation(report)
                    if payload.get('decision') != 'hint':
                        with db() as con:
                            report_validation.decide(validation, payload, con, iso_local())
                        return json_response(self, {'ok': True})
                item = next((i for i in validation['issues'] if i['key']==payload.get('key')),None)
                if not item:
                    raise ValueError('Controleer de periode opnieuw.')
                row = report['rows'][item['row_number']-1]
                a,b = row['origin'],row['destination']
                if item['code'].endswith('address_missing'):
                    stop = a if item['stop_id']==a['id'] else b
                    if stop.get('latitude') is not None and stop.get('longitude') is not None:
                        return json_response(self, nearby_house_numbers(stop['latitude'],stop['longitude']))
                else:
                    coords = [s.get(k) for s in (a,b) for k in ('latitude','longitude')]
                    if None not in coords:
                        return json_response(self, get_route_distance(*coords))
                raise ValueError('Locatie ontbreekt. Controleer de rit handmatig.')
            me = re.fullmatch(r'/api/business/(\d+)/edit', path)
            if me:
                return json_response(self, edit_business_trip(int(me.group(1)), payload))
            return json_response(self, {'error': 'Niet gevonden'}, 404)
        except assistant.AssistantArrivalQueueError as e:
            return json_response(self, {
                'error': str(e),
                'code': e.code,
                'blocking_arrival_id': e.blocking_arrival_id,
                'blocking_departure_at': e.blocking_departure_at,
            }, 409)
        except FuelReceiptLinkConflict as e:
            return json_response(self, {'error': str(e), 'code': e.code}, 409)
        except FuelKilometerConflict as e:
            return json_response(self, {
                'error': str(e), 'code': 'FUEL_KILOMETER_CONFLICT',
                'conflicts': e.conflicts, 'confirmation_key': e.confirmation_key,
            }, 409)
        except ValueError as e:
            return json_response(self, {'error': str(e)}, 400)
        except Exception as e:
            print('POST error:', repr(e))
            return json_response(self, {'error': 'Opslaan mislukt.'}, 500)

    @administration_serialized
    def do_DELETE(self) -> None:
        path, _ = self._path()
        if not self._authorize_mutation():
            return
        ma = re.fullmatch(r'/api/assistant/(\d+)', path)
        if ma:
            try:
                dismiss_assistant_arrival(int(ma.group(1)))
                return json_response(self, {'ok': True})
            except assistant.AssistantArrivalQueueError as e:
                return json_response(self, {
                    'error': str(e),
                    'code': e.code,
                    'blocking_arrival_id': e.blocking_arrival_id,
                    'blocking_departure_at': e.blocking_departure_at,
                }, 409)
            except ValueError as e:
                return json_response(self, {'error': str(e)}, 400)
            except Exception:
                return json_response(self, {'error': 'Ritsuggestie verwijderen mislukt.'}, 500)
        mkp = re.fullmatch(r'/api/known-places/(\d+)', path)
        if mkp:
            try:
                delete_known_place(int(mkp.group(1)))
                return json_response(self, {'ok': True})
            except Exception:
                return json_response(self, {'error': 'Bekende plek verwijderen mislukt.'}, 500)
        mt = re.fullmatch(r'/api/business/(\d+)', path)
        if mt:
            try:
                delete_business_trip(int(mt.group(1)))
                return json_response(self, {'ok': True})
            except Exception:
                return json_response(self, {'error': 'Zakelijke rit verwijderen mislukt.'}, 500)
        oil_match = re.fullmatch(r'/api/maintenance/oil/(\d+)', path)
        if oil_match:
            try:
                with DB_LOCK, db() as con:
                    oil_history.delete_entry(con, int(oil_match.group(1)),
                                             confirmed=self.headers.get('X-Confirm-Delete') == 'yes')
                return json_response(self, {'ok': True})
            except oil_history.OilEntryNotFound as exc:
                return json_response(self, {'error': str(exc)}, 404)
            except ValueError as exc:
                return json_response(self, {'error': str(exc)}, 400)
        m = re.fullmatch(r'/api/events/(\d+)', path)
        if not m:
            return json_response(self, {'error': 'Niet gevonden'}, 404)
        try:
            delete_event(int(m.group(1)))
            return json_response(self, {'ok': True})
        except Exception:
            return json_response(self, {'error': 'Verwijderen mislukt.'}, 500)

    def serve_archive_entry(self, entry_id: str, download: bool = False) -> None:
        try:
            with DB_LOCK, db() as con:
                path, filename = receipt_archive.entry(
                    con, DATA_DIR / 'receipt_archive', RECEIPT_DIR, entry_id)
            data = path.read_bytes()
        except (FileNotFoundError, OSError):
            return json_response(self, {'error': 'Tankbon niet gevonden.'}, 404)
        ctype = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                 '.png': 'image/png', '.webp': 'image/webp',
                 '.heic': 'image/heic', '.heif': 'image/heif'}.get(path.suffix.lower(),
                                                               'application/octet-stream')
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Disposition', ('attachment' if download else 'inline')
                         + "; filename*=UTF-8''" + quote(filename))
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def export_receipt_archive(self) -> None:
        try:
            with DB_LOCK, db() as con:
                data = receipt_archive.export_zip(con, DATA_DIR / 'receipt_archive', RECEIPT_DIR)
        except (FileNotFoundError, OSError):
            return json_response(self, {'error': 'Een archiefbestand ontbreekt. Niets verwijderd.'}, 409)
        self.send_response(200)
        self.send_header('Content-Type', 'application/zip')
        self.send_header('Content-Disposition', 'attachment; filename="tankbonnenarchief.zip"')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def serve_receipt(self, event_id: int) -> None:
        with DB_LOCK, db() as con:
            row=con.execute('SELECT receipt_path FROM events WHERE id=?',(event_id,)).fetchone()
        if not row or not row['receipt_path']:
            return json_response(self, {'error':'Geen tankbon gevonden.'},404)
        name=Path(str(row['receipt_path'])).name; path=RECEIPT_DIR/name
        if not path.exists(): return json_response(self, {'error':'Tankbonbestand ontbreekt.'},404)
        ctype={'.jpg':'image/jpeg','.jpeg':'image/jpeg','.png':'image/png','.webp':'image/webp','.heic':'image/heic','.heif':'image/heif'}.get(path.suffix.lower(),'application/octet-stream')
        data=path.read_bytes(); self.send_response(200); self.send_header('Content-Type',ctype); self.send_header('Content-Length',str(len(data))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(data)

    def export_csv(self) -> None:
        rows = rows_events()
        output = io.StringIO()
        writer = csv.writer(output, delimiter=';')
        writer.writerow(['datum_tijd','type','kilometerstand','delta_km','liters','prijs_per_liter','kosten','tankstation_handmatig','google_place_id','latitude','longitude','locatie_nauwkeurigheid_m','locatie_bron','volgetankt','notitie'])
        for r in rows:
            writer.writerow([
                r['created_at'], r['type'], r['odometer'], r.get('delta_km',0), r.get('liters','') or '', r.get('price_per_liter','') or '',
                round(float(r.get('cost') or 0),2) if r['type']=='fuel' else '', r.get('station','') or '',
                r.get('place_id','') or '', r.get('latitude','') if r.get('latitude') is not None else '',
                r.get('longitude','') if r.get('longitude') is not None else '',
                r.get('location_accuracy','') if r.get('location_accuracy') is not None else '', r.get('location_source','') or '',
                'ja' if int(r.get('full_tank') or 0) else 'nee', r.get('note','') or ''
            ])
        data = output.getvalue().encode('utf-8-sig')
        self.send_response(200)
        self.send_header('Content-Type', 'text/csv; charset=utf-8')
        self.send_header('Content-Disposition', 'attachment; filename="rit_tank_export.csv"')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


    def export_business_csv(self, period: str = 'all', year=None, month=None, *, allow_warnings=False) -> None:
        try:
            report = checked_business_report(period, year, month, allow_warnings)
        except ReportValidationError as exc:
            return json_response(self, {'error': str(exc), **exc.validation}, exc.status_code)
        except ValueError as exc:
            return json_response(self, {'error': str(exc)}, 400)
        km_rate = report['rate']
        rate_text = pdf_report.format_decimal_plain(km_rate)
        output=io.StringIO(); writer=csv.writer(output,delimiter=';')
        writer.writerow(['rit_id','ritsoort_samenvatting','status','doel','klant','start_datum_tijd','eind_datum_tijd','totaal_km','zakelijk_km','prive_km','prive_omrijkm','afwijkende_route','stop_nr','stop_datum_tijd','kilometerstand','segment_km','segment_ritsoort','classificatie_bron','suggestie','suggestie_reden','latitude','longitude','google_place_id','bekende_plek','locatie_label_live','notitie','km_reimbursement_rate','reimbursement_eur','tankstop'])
        for enriched in report['trips']:
            if enriched.get('trip_type') == 'business':
                reimbursement = pdf_report.calculate_km_reimbursement(enriched.get('km'), km_rate)
                for stop in enriched.get('stops',[]):
                    writer.writerow([enriched['id'],enriched.get('trip_type_label') or '',enriched['status'],enriched.get('purpose') or '',enriched.get('client') or '',enriched.get('started_at') or '',enriched.get('ended_at') or '',enriched.get('km') or 0,enriched.get('business_km') or 0,enriched.get('private_km') or 0,enriched.get('private_detour_km') or 0,enriched.get('deviating_route') or '',stop.get('sequence_no'),stop.get('created_at'),stop.get('odometer'),stop.get('segment_km') or 0,stop.get('segment_trip_type_label') or '',stop.get('segment_classification_source') or '',stop.get('segment_suggested_type') or '',stop.get('segment_suggestion_reason') or '',stop.get('latitude') if stop.get('latitude') is not None else '',stop.get('longitude') if stop.get('longitude') is not None else '',stop.get('place_id') or '',stop.get('known_place_name') or '',stop.get('report_address') or '',stop.get('note') or '',rate_text,pdf_report.format_decimal_plain(reimbursement),'⛽' if stop.get('fuel_event_id') else ''])
        data=output.getvalue().encode('utf-8-sig'); self.send_response(200); self.send_header('Content-Type','text/csv; charset=utf-8'); self.send_header('Content-Disposition','attachment; filename="zakelijke_kilometerregistratie_export.csv"'); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)

    def export_business_pdf(self, period: str = 'month', year: str | None = None, month: str | None = None,
                            *, allow_warnings=False, preview=False) -> None:
        try:
            report = checked_business_report(period, year, month, allow_warnings)
            result = business_pdf(period, year, month, preview=preview, report=report)
            if preview:
                return json_response(self, result)
            data, filename = result
        except ReportValidationError as exc:
            return json_response(self, {'error': str(exc), **exc.validation}, exc.status_code)
        except ValueError as exc:
            return json_response(self, {'error': str(exc)}, 400)
        except Exception as exc:
            print(f'PDF export mislukt: {type(exc).__name__}', flush=True)
            return json_response(self, {'error': 'PDF maken mislukt. Controleer het app-logboek.'}, 500)
        self.send_response(200)
        self.send_header('Content-Type', 'application/pdf')
        self.send_header('Content-Disposition', f'inline; filename="{filename}"')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    init_db()
    _recover_reset_receipts()
    publish_sensors_async()
    start_assistant_threads()
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    print(f'Rit & Tank {APP_VERSION} gestart op poort {PORT}')
    server.serve_forever()


if __name__ == '__main__':
    main()
