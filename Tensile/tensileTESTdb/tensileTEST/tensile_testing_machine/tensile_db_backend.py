"""
Flask Backend for Tensile Testing Machine
Complete integration with SQLite database, authentication, and data persistence
"""

from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file
from flask_socketio import SocketIO, emit
from flask_cors import CORS
from datetime import datetime
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak, Image
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
import json
import os
import io
import sqlite3
import base64
from functools import wraps
from contextlib import contextmanager

app = Flask(__name__)
app.config['SECRET_KEY'] = 'tensile_testing_secret_key_2024'
CORS(app)

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

# Database file
DATABASE = 'tensile_testing.db'

# In-memory caches for non-critical data
alerts = []
current_sensor_data = {
    'force': 0,
    'displacement': 0,
    'diameter': 10,
    'timestamp': datetime.now().isoformat(),
    'overload': False,
    'buzzer_status': False,
    'material_broken': False,
    'strain_percentage': 0.0,
    'source': 'unknown'
}

active_test = {
    'running': False,
    'specification': None,
    'start_time': None,
    'session_id': None,
    'overload_threshold': 1000,
    # 🔥 Peak tracking (used for final results)
    'peak_force': 0.0,
    'peak_displacement': 0.0
}

overload_alerts_sent = {}


# ==================== DATABASE SETUP ====================

@contextmanager
def get_db():
    """Context manager for database connections"""
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def init_database():
    """Initialize database with all required tables"""
    with get_db() as conn:
        cursor = conn.cursor()

        # Users table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        ''')

        # Specifications table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS specifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                material_type TEXT NOT NULL,
                shape TEXT NOT NULL,
                diameter REAL,
                height REAL, -- 🔥 NEW
                length REAL,
                breadth REAL,
                original_length REAL DEFAULT 100,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        ''')


        # Test sessions table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS test_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                specification_id INTEGER,
                start_time TEXT NOT NULL,
                end_time TEXT,
                final_force REAL,
                final_displacement REAL,
                final_diameter REAL,
                material_broken INTEGER DEFAULT 0,
                overload_detected INTEGER DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users (id),
                FOREIGN KEY (specification_id) REFERENCES specifications (id)
            )
        ''')

        # Reports table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS reports (
                                                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                                                   user_id INTEGER NOT NULL,
                                                   material_type TEXT NOT NULL,
                                                   created_at TEXT NOT NULL,
                                                   FOREIGN KEY (user_id) REFERENCES users (id)
            )
        ''')

        # User settings table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                theme TEXT DEFAULT 'light',
                notifications INTEGER DEFAULT 1,
                auto_save INTEGER DEFAULT 1,
                sound_enabled INTEGER DEFAULT 0,
                overload_threshold REAL DEFAULT 1000,
                FOREIGN KEY (user_id) REFERENCES users (id)
            )
        ''')

        conn.commit()
        print("✅ Database initialized successfully!")


# ==================== DECORATORS ====================

def login_required(f):
    """Decorator to check if user is logged in"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login_page'))
        return f(*args, **kwargs)
    return decorated_function


# ==================== PAGE ROUTES ====================

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('specification_page'))
    return redirect(url_for('login_page'))


@app.route('/login')
def login_page():
    if 'user_id' in session:
        return redirect(url_for('specification_page'))
    return render_template('login.html')


@app.route('/login.html')
def login_html():
    if 'user_id' in session:
        return redirect(url_for('specification_page'))
    return render_template('login.html')


@app.route('/specification')
@login_required
def specification_page():
    return render_template('specification.html')


@app.route('/readings')
@login_required
def readings_page():
    return render_template('readings.html')


@app.route('/notifications')
@login_required
def notifications_page():
    return render_template('notifications.html')


@app.route('/settings')
@login_required
def settings_page():
    return render_template('settings.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login_page'))


# ==================== AUTHENTICATION API ====================

@app.route('/api/auth/register', methods=['POST'])
def register():
    data = request.json

    email = data.get('email', '').strip().lower()
    name = data.get('name', '').strip()
    password = data.get('password', '')

    # Validation
    if not email or not name or not password:
        return jsonify({'error': 'Missing required fields'}), 400

    if '@' not in email:
        return jsonify({'error': 'Invalid email format'}), 400

    if len(password) < 8:
        return jsonify({'error': 'Password must be at least 8 characters'}), 400

    if not any(c.isupper() for c in password):
        return jsonify({'error': 'Password must contain uppercase letter'}), 400

    if not any(c.islower() for c in password):
        return jsonify({'error': 'Password must contain lowercase letter'}), 400

    if not any(c.isdigit() for c in password):
        return jsonify({'error': 'Password must contain number'}), 400

    if not any(c in '!@#$%^&*()_+-=[]{};\':"|,.<>/?\\' for c in password):
        return jsonify({'error': 'Password must contain special character'}), 400

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Check if user already exists
            cursor.execute('SELECT id FROM users WHERE email = ?', (email,))
            if cursor.fetchone():
                return jsonify({'error': 'User already exists with this email'}), 409

            # Insert new user
            cursor.execute('''
                INSERT INTO users (name, email, password, created_at)
                VALUES (?, ?, ?, ?)
            ''', (name, email, password, datetime.now().isoformat()))

            user_id = cursor.lastrowid

            # Create default settings for user
            cursor.execute('''
                INSERT INTO user_settings (user_id)
                VALUES (?)
            ''', (user_id,))

            conn.commit()

        create_alert(
            'New User Registration',
            f'New user registered: {name} ({email})',
            'info'
        )

        return jsonify({
            'success': True,
            'message': 'User registered successfully'
        }), 201

    except sqlite3.IntegrityError:
        return jsonify({'error': 'User already exists with this email'}), 409
    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/auth/check-email', methods=['POST'])
def check_email():
    data = request.json
    email = data.get('email', '').strip().lower()

    if not email:
        return jsonify({'error': 'Email required'}), 400

    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT id FROM users WHERE email = ?', (email,))
            user = cursor.fetchone()

        return jsonify({'exists': user is not None}), 200
    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/auth/login', methods=['POST'])
def login():
    data = request.json

    email = data.get('email', '').strip().lower()
    password = data.get('password', '')

    if not email or not password:
        return jsonify({'error': 'Email and password required'}), 400

    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT id, name, email, password 
                FROM users 
                WHERE email = ?
            ''', (email,))

            user = cursor.fetchone()

        if not user or user['password'] != password:
            return jsonify({'error': 'Invalid email or password'}), 401

        # Set session
        session['user_id'] = user['id']
        session['user_name'] = user['name']
        session['user_email'] = user['email']

        create_alert(
            'User Login',
            f'User logged in: {user["name"]}',
            'info'
        )

        return jsonify({
            'success': True,
            'message': 'Login successful',
            'user': {
                'id': user['id'],
                'name': user['name'],
                'email': user['email']
            }
        }), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/auth/user', methods=['GET'])
def get_current_user():
    if 'user_id' not in session:
        return jsonify({'error': 'Not authenticated'}), 401

    return jsonify({
        'user': {
            'id': session.get('user_id'),
            'name': session.get('user_name'),
            'email': session.get('user_email')
        }
    }), 200


# ==================== SETTINGS API ====================

@app.route('/api/settings/theme', methods=['GET', 'POST'])
@login_required
def handle_theme():
    user_id = session.get('user_id')

    if request.method == 'POST':
        data = request.json
        theme = data.get('theme', 'light')

        if theme not in ['light', 'dark']:
            return jsonify({'error': 'Invalid theme. Choose light or dark'}), 400

        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    UPDATE user_settings 
                    SET theme = ? 
                    WHERE user_id = ?
                ''', (theme, user_id))
                conn.commit()

            create_alert(
                'Theme Changed',
                f'Theme preference updated to {theme}',
                'info'
            )

            socketio.emit('theme_changed', {'theme': theme})

            return jsonify({
                'success': True,
                'message': f'Theme set to {theme}',
                'theme': theme
            }), 200

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500

    else:
        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT theme 
                    FROM user_settings 
                    WHERE user_id = ?
                ''', (user_id,))

                result = cursor.fetchone()
                theme = result['theme'] if result else 'light'

            return jsonify({
                'theme': theme,
                'user_id': user_id
            }), 200

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/settings', methods=['GET', 'POST'])
@login_required
def handle_settings():
    user_id = session.get('user_id')

    if request.method == 'POST':
        data = request.json

        try:
            with get_db() as conn:
                cursor = conn.cursor()

                updates = []
                params = []

                if 'theme' in data:
                    updates.append('theme = ?')
                    params.append(data['theme'])

                if 'notifications' in data:
                    updates.append('notifications = ?')
                    params.append(1 if data['notifications'] else 0)

                if 'autoSave' in data:
                    updates.append('auto_save = ?')
                    params.append(1 if data['autoSave'] else 0)

                if 'soundEnabled' in data:
                    updates.append('sound_enabled = ?')
                    params.append(1 if data['soundEnabled'] else 0)

                if 'overload_threshold' in data:
                    updates.append('overload_threshold = ?')
                    params.append(data['overload_threshold'])
                    active_test['overload_threshold'] = data['overload_threshold']

                if updates:
                    params.append(user_id)
                    query = f"UPDATE user_settings SET {', '.join(updates)} WHERE user_id = ?"
                    cursor.execute(query, params)
                    conn.commit()

            return jsonify({
                'success': True,
                'message': 'Settings updated successfully'
            }), 200

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500

    else:
        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT theme, notifications, auto_save, sound_enabled, overload_threshold
                    FROM user_settings 
                    WHERE user_id = ?
                ''', (user_id,))

                result = cursor.fetchone()

                if result:
                    settings = {
                        'theme': result['theme'],
                        'notifications': bool(result['notifications']),
                        'autoSave': bool(result['auto_save']),
                        'soundEnabled': bool(result['sound_enabled']),
                        'overload_threshold': result['overload_threshold']
                    }
                else:
                    settings = {
                        'theme': 'light',
                        'notifications': True,
                        'autoSave': True,
                        'soundEnabled': False,
                        'overload_threshold': 1000
                    }

            return jsonify({'settings': settings}), 200

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/settings/clear-all', methods=['POST'])
@login_required
def clear_all_settings():
    user_id = session.get('user_id')

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Clear user's specifications
            cursor.execute('DELETE FROM specifications WHERE user_id = ?', (user_id,))

            # Clear user's test sessions
            cursor.execute('DELETE FROM test_sessions WHERE user_id = ?', (user_id,))

            # Clear user's reports
            cursor.execute('DELETE FROM reports WHERE user_id = ?', (user_id,))

            # Reset user settings to default
            cursor.execute('''
                UPDATE user_settings 
                SET theme = 'light', 
                    notifications = 1, 
                    auto_save = 1, 
                    sound_enabled = 0,
                    overload_threshold = 1000
                WHERE user_id = ?
            ''', (user_id,))

            conn.commit()

        # Clear in-memory alerts
        global alerts, overload_alerts_sent
        alerts = []
        overload_alerts_sent = {}

        create_alert(
            'Data Cleared',
            'All your application data has been cleared',
            'warning'
        )

        return jsonify({
            'success': True,
            'message': 'All data cleared successfully'
        }), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


# ==================== SPECIFICATIONS API ====================

@app.route('/api/specifications', methods=['GET', 'POST'])
@login_required
def handle_specifications():
    user_id = session.get('user_id')

    if request.method == 'POST':
        data = request.json

        if not data.get('material_type') or not data.get('shape'):
            return jsonify({'error': 'Missing required fields'}), 400

        shape = data['shape']
        diameter = data.get('diameter')
        length = data.get('length')
        breadth = data.get('breadth')
        height = data.get('height')  # 🔥 NEW

        if shape == 'Cylindrical':
            if not diameter or not height:
                return jsonify({'error': 'Diameter and height required for cylindrical shape'}), 400

        if shape == 'Rectangular':
            if not length or not breadth:
                return jsonify({'error': 'Length and breadth required for rectangular shape'}), 400

        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    INSERT INTO specifications
                    (user_id, material_type, shape, diameter, height, length, breadth, original_length, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                               ''', (
                    user_id,
                    data['material_type'],
                    shape,
                    data.get('diameter'),
                    data.get('height'),  # 🔥 NEW
                    data.get('length'),
                    data.get('breadth'),
                    data.get('original_length', 100),
                    datetime.now().isoformat()
                ))

                spec_id = cursor.lastrowid
                conn.commit()

                # Fetch the created specification
                cursor.execute('SELECT * FROM specifications WHERE id = ?', (spec_id,))
                spec = dict(cursor.fetchone())

            session['current_specification'] = spec

            create_alert(
                'Specification Created',
                f'New specification added: {spec["material_type"]} - {spec["shape"]}',
                'success'
            )

            return jsonify({
                'success': True,
                'message': 'Specification saved successfully',
                'specification': spec
            }), 201

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500

    else:
        try:
            with get_db() as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    SELECT * FROM specifications 
                    WHERE user_id = ? 
                    ORDER BY created_at DESC 
                    LIMIT 20
                ''', (user_id,))

                specs = [dict(row) for row in cursor.fetchall()]

            return jsonify({'specifications': specs}), 200

        except Exception as e:
            return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/specifications/<int:spec_id>', methods=['GET', 'DELETE'])
@login_required
def handle_specification(spec_id):
    user_id = session.get('user_id')

    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM specifications 
                WHERE id = ? AND user_id = ?
            ''', (spec_id, user_id))

            spec = cursor.fetchone()

            if not spec:
                return jsonify({'error': 'Specification not found'}), 404

            if request.method == 'DELETE':
                cursor.execute('DELETE FROM specifications WHERE id = ?', (spec_id,))
                conn.commit()

                create_alert('Specification Deleted', f'Deleted specification ID: {spec_id}', 'warning')
                return jsonify({'success': True, 'message': 'Specification deleted'}), 200

            return jsonify({'specification': dict(spec)}), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


# ==================== TEST CONTROL API ====================

@app.route('/api/test/start', methods=['POST'])
@login_required
def start_test():
    if active_test['running']:
        return jsonify({'error': 'Test already running'}), 400

    user_id = session.get('user_id')
    data = request.json or {}
    spec_id = data.get('specification_id')

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            if spec_id:
                cursor.execute('''
                    SELECT * FROM specifications 
                    WHERE id = ? AND user_id = ?
                ''', (spec_id, user_id))
                spec = cursor.fetchone()

                if not spec:
                    return jsonify({'error': 'Specification not found'}), 404

                spec = dict(spec)
            else:
                spec = session.get('current_specification')
                if not spec:
                    cursor.execute('''
                        SELECT * FROM specifications 
                        WHERE user_id = ? 
                        ORDER BY created_at DESC 
                        LIMIT 1
                    ''', (user_id,))
                    result = cursor.fetchone()

                    if not result:
                        return jsonify({'error': 'No specification selected'}), 400

                    spec = dict(result)

            # Create test session in database
            cursor.execute('''
                INSERT INTO test_sessions 
                (user_id, specification_id, start_time)
                VALUES (?, ?, ?)
            ''', (user_id, spec.get('id'), datetime.now().isoformat()))

            session_id = cursor.lastrowid
            conn.commit()

        active_test['running'] = True
        active_test['specification'] = spec
        active_test['start_time'] = datetime.now().isoformat()
        active_test['session_id'] = session_id

        # 🔥 reset peaks for this test
        active_test['peak_force'] = 0.0
        active_test['peak_displacement'] = 0.0

        current_sensor_data['force'] = 0
        current_sensor_data['displacement'] = 0
        current_sensor_data['diameter'] = spec.get('diameter', 10)
        current_sensor_data['overload'] = False
        current_sensor_data['buzzer_status'] = False
        current_sensor_data['material_broken'] = False
        current_sensor_data['strain_percentage'] = 0.0

        create_alert(
            'Test Started',
            f'Tensile test started for {spec["material_type"]} - {spec["shape"]}',
            'info'
        )

        socketio.emit('test_started', {
            'specification': spec,
            'timestamp': active_test['start_time'],
            'session_id': session_id
        })

        return jsonify({
            'success': True,
            'message': 'Test started successfully',
            'test': active_test
        }), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/test/stop', methods=['POST'])
@login_required
def stop_test():
    if not active_test['running']:
        return jsonify({'error': 'No test running'}), 400

    try:
        # 🔥 Use peak values if available, otherwise fall back to last reading / break values
        final_force = active_test.get('peak_force', 0.0)
        if final_force == 0.0:
            final_force = current_sensor_data.get('break_force', current_sensor_data.get('force', 0.0))

        final_displacement = active_test.get('peak_displacement', 0.0)
        if final_displacement == 0.0:
            final_displacement = current_sensor_data.get('break_disp', current_sensor_data.get('displacement', 0.0))

        with get_db() as conn:
            cursor = conn.cursor()

            # Update test session with final data
            cursor.execute('''
                UPDATE test_sessions 
                SET end_time = ?,
                    final_force = ?,
                    final_displacement = ?,
                    final_diameter = ?,
                    material_broken = ?,
                    overload_detected = ?
                WHERE id = ?
            ''', (
                datetime.now().isoformat(),
                final_force,
                final_displacement,
                current_sensor_data.get('diameter', 10.0),
                1 if current_sensor_data.get('material_broken') else 0,
                1 if current_sensor_data.get('overload') else 0,
                active_test['session_id']
            ))

            conn.commit()

            # Fetch complete test session for response / websocket
            cursor.execute('''
                SELECT ts.*, s.material_type, s.shape 
                FROM test_sessions ts
                LEFT JOIN specifications s ON ts.specification_id = s.id
                WHERE ts.id = ?
            ''', (active_test['session_id'],))

            test_session = dict(cursor.fetchone())

        # Use final_force in alert text
        create_alert(
            'Test Stopped',
            f'Test completed. Final force: {final_force:.2f}N',
            'warning'
        )

        # Reset active test state
        active_test['running'] = False
        active_test['specification'] = None
        active_test['start_time'] = None
        active_test['session_id'] = None
        active_test['peak_force'] = 0.0
        active_test['peak_displacement'] = 0.0

        socketio.emit('test_stopped', {
            'test_session': test_session,
            'timestamp': datetime.now().isoformat()
        })

        return jsonify({
            'success': True,
            'message': 'Test stopped successfully',
            'test_session': test_session
        }), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


@app.route('/api/test/sessions', methods=['GET'])
@login_required
def get_test_sessions():
    user_id = session.get('user_id')

    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT ts.*, s.material_type, s.shape 
                FROM test_sessions ts
                LEFT JOIN specifications s ON ts.specification_id = s.id
                WHERE ts.user_id = ?
                ORDER BY ts.start_time DESC
                LIMIT 20
            ''', (user_id,))

            sessions = [dict(row) for row in cursor.fetchall()]

        return jsonify({'sessions': sessions}), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


# ==================== SENSOR DATA API ====================

@app.route('/api/sensor/data', methods=['GET', 'POST'])
def handle_sensor_data():
    if request.method == 'POST':
        data = request.json or {}

        source = data.get('source', 'unknown')
        if source != 'ESP32_REAL_SENSORS':
            return jsonify({
                'error': 'Invalid data source',
                'received_source': source
            }), 400

        # Basic values from ESP32
        force = float(data.get('force', 0))
        displacement = float(data.get('displacement', 0))
        diameter = float(data.get('diameter', 10))

        # Optional peak/break values from ESP32 (we keep them but don't depend on them)
        break_force = data.get('break_force')
        break_disp = data.get('break_disp')

        # 🔹 If ESP32 tells us break info, mark as broken
        if break_force is not None or break_disp is not None:
            current_sensor_data['material_broken'] = True
        # (strain-based break detection stays as an additional fallback below)


        current_sensor_data['force'] = force
        current_sensor_data['displacement'] = displacement
        current_sensor_data['diameter'] = diameter
        current_sensor_data['timestamp'] = datetime.now().isoformat()
        current_sensor_data['source'] = source

        if break_force is not None:
            current_sensor_data['break_force'] = float(break_force)
        if break_disp is not None:
            current_sensor_data['break_disp'] = float(break_disp)

        # 🔥 Track peak force & displacement on backend while test is running
        if active_test['running']:
            if force > active_test.get('peak_force', 0.0):
                active_test['peak_force'] = force
                active_test['peak_displacement'] = displacement

        # Calculate strain percentage if we have an active specification
        spec = active_test['specification']
        if spec:
            original_length = spec.get('original_length', 100)
            strain_percentage = (displacement / original_length) * 100
            current_sensor_data['strain_percentage'] = strain_percentage

            # Detect material break based on strain > 100% or very small diameter
            if strain_percentage > 100 or diameter < 1:
                current_sensor_data['material_broken'] = True

                # Only alert once per test session
                if active_test['running'] and not hasattr(handle_sensor_data, 'break_alerted'):
                    create_alert(
                        'MATERIAL BREAK DETECTED',
                        f'Material fractured at strain: {strain_percentage:.2f}%',
                        'danger'
                    )
                    socketio.emit('material_break', {
                        'strain': strain_percentage,
                        'diameter': diameter,
                        'timestamp': current_sensor_data['timestamp']
                    })
                    handle_sensor_data.break_alerted = True
            else:
                current_sensor_data['material_broken'] = False
                if hasattr(handle_sensor_data, 'break_alerted'):
                    delattr(handle_sensor_data, 'break_alerted')

        # Overload detection
        if force > active_test['overload_threshold']:
            current_sensor_data['overload'] = True
            current_sensor_data['buzzer_status'] = True

            session_id = active_test['session_id']
            if session_id not in overload_alerts_sent:
                create_alert(
                    'OVERLOAD DETECTED',
                    f'Force exceeded safe limit: {force:.2f}N (Threshold: {active_test["overload_threshold"]}N). Buzzer activated.',
                    'danger'
                )
                overload_alerts_sent[session_id] = True
                socketio.emit('overload_triggered', {
                    'force': force,
                    'threshold': active_test['overload_threshold'],
                    'timestamp': current_sensor_data['timestamp']
                })
        else:
            # Clear overload if we were previously overloaded
            if current_sensor_data.get('overload'):
                current_sensor_data['overload'] = False
                current_sensor_data['buzzer_status'] = False
                create_alert(
                    'Overload Cleared',
                    f'Force returned to safe levels: {force:.2f}N. Buzzer deactivated.',
                    'success'
                )
                socketio.emit('overload_cleared', {
                    'force': force,
                    'timestamp': current_sensor_data['timestamp']
                })

        if active_test['running']:
            print(
                f"📊 Sensor: Force={force:.2f}N, Disp={displacement:.2f}mm, "
                f"Overload={current_sensor_data.get('overload', False)}, "
                f"Break={current_sensor_data.get('material_broken', False)}, "
                f"PeakForce={active_test.get('peak_force', 0.0):.2f}"
            )

        # Push to all connected clients
        socketio.emit('sensor_update', current_sensor_data)

        return jsonify({'success': True, 'message': 'Sensor data received'}), 200

    # GET: frontend polling
    return jsonify(current_sensor_data), 200


# ==================== ALERTS API ====================

@app.route('/api/alerts', methods=['GET'])
@login_required
def get_alerts():
    return jsonify({'alerts': alerts[-100:]}), 200


@app.route('/api/alerts/clear', methods=['POST'])
@login_required
def clear_alerts():
    alerts.clear()
    return jsonify({'success': True, 'message': 'Alerts cleared'}), 200


@app.route('/api/test/status', methods=['GET'])
def test_status():
    return jsonify({
        'running': active_test['running'],
        'specification': active_test['specification'],
        'start_time': active_test['start_time'],
        'session_id': active_test['session_id'],
        'current_data': current_sensor_data,
        'overload_threshold': active_test['overload_threshold']
    }), 200


# ==================== REPORT GENERATION ====================

@app.route('/api/reports/generate', methods=['POST'])
@login_required
def generate_report():
    user_id = session.get('user_id')

    try:
        data = request.json or {}

        # ---------- Basic inputs from frontend ----------
        material_type = data.get('material_type', 'Unknown')
        specification = data.get('specification') or {}
        spec_id = data.get('specification_id') or specification.get('id')

        # Prefer explicit original_length from payload, then specification, then default
        original_length = data.get('original_length')
        if original_length is None:
            original_length = specification.get('original_length', 100)
        try:
            original_length = float(original_length)
        except (TypeError, ValueError):
            original_length = 100.0

        area = data.get('area')
        try:
            area = float(area) if area is not None else 0.0
        except (TypeError, ValueError):
            area = 0.0

        final_force = data.get('final_force', 0.0) or 0.0
        final_displacement = data.get('final_displacement', 0.0) or 0.0
        try:
            final_force = float(final_force)
        except (TypeError, ValueError):
            final_force = 0.0
        try:
            final_displacement = float(final_displacement)
        except (TypeError, ValueError):
            final_displacement = 0.0

        material_broken = bool(data.get('material_broken', False))
        duration = data.get('duration', 'N/A')

        test_data = data.get('test_data') or {}
        # support both { testHistory: [...] } or direct array
        history = []
        if isinstance(test_data, dict) and 'testHistory' in test_data:
            history = test_data.get('testHistory', []) or []
        elif isinstance(test_data, list):
            history = test_data
        else:
            history = []

        # ---------- Compute statistics ----------
        if history:
            try:
                max_force = max(float(p.get('force', 0.0)) for p in history)
            except Exception:
                max_force = final_force
            # Use provided final_displacement if present, else max from history
            try:
                hist_max_disp = max(float(p.get('displacement', 0.0)) for p in history)
            except Exception:
                hist_max_disp = 0.0
            effective_disp = final_displacement if final_displacement and final_displacement > 0 else hist_max_disp
        else:
            max_force = final_force
            effective_disp = final_displacement

        if area > 0:
            max_stress = max_force / area  # N/mm²
        else:
            max_stress = 0.0

        if original_length > 0:
            max_strain_pct = (effective_disp / original_length) * 100.0
        else:
            max_strain_pct = 0.0

        # ---------- PDF setup ----------
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            topMargin=0.5 * inch,
            bottomMargin=0.5 * inch,
            leftMargin=0.5 * inch,
            rightMargin=0.5 * inch
        )
        elements = []

        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            'CustomTitle',
            parent=styles['Heading1'],
            fontSize=18,
            textColor=colors.HexColor('#161819'),
            spaceAfter=10,
            alignment=TA_CENTER
        )

        heading_style = ParagraphStyle(
            'SectionHeading',
            parent=styles['Heading2'],
            fontSize=12,
            textColor=colors.black,
            spaceBefore=6,
            spaceAfter=4
        )

        right_info_style = ParagraphStyle(
            'RightInfo',
            parent=styles['Normal'],
            fontSize=9,
            alignment=TA_RIGHT
        )

        normal_small = ParagraphStyle(
            'NormalSmall',
            parent=styles['Normal'],
            fontSize=9,
            leading=10
        )

        # ---------- Title ----------
        elements.append(Paragraph("Tensile Testing Machine Report", title_style))
        elements.append(Spacer(1, 0.08 * inch))

        # ---------- Top info row (Specification ID left, Date right) ----------
        spec_id_text = f"<b>Specification ID:</b> {spec_id}" if spec_id else "<b>Specification ID:</b> -"
        left_txt = f"<b>Material:</b> {material_type}<br/>{spec_id_text}"
        right_txt = f"<b>Test Date:</b> {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        info_table = Table(
            [
                [
                    Paragraph(left_txt, normal_small),
                    Paragraph(right_txt, right_info_style)
                ]
            ],
            colWidths=[260, 260]
        )
        info_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP')
        ]))
        elements.append(info_table)
        elements.append(Spacer(1, 0.1 * inch))

        # ---------- Specification details ----------
        elements.append(Paragraph("Specification Details", heading_style))

        shape = specification.get('shape', '-')
        spec_lines = []
        spec_lines.append(f"Material Type: {material_type}")
        spec_lines.append(f"Shape: {shape}")
        if specification.get('diameter') is not None:
            spec_lines.append(f"Diameter: {specification['diameter']} mm")
        if specification.get('height') is not None:
            spec_lines.append(f"Height: {specification['height']} mm")
        if specification.get('length') is not None:
            spec_lines.append(f"Length: {specification['length']} mm")
        if specification.get('breadth') is not None:
            spec_lines.append(f"Breadth: {specification['breadth']} mm")
        if original_length is not None:
            spec_lines.append(f"Original Gauge Length: {original_length:.2f} mm")
        if area and area > 0:
            spec_lines.append(f"Area used for stress: {area:.2f} mm²")

        for line in spec_lines:
            elements.append(Paragraph(line, normal_small))

        elements.append(Spacer(1, 0.12 * inch))

        # ---------- Test Summary table ----------
        elements.append(Paragraph("Test Summary", heading_style))

        summary_data = [
            ["Duration", f"{duration}"],
            ["Maximum Force", f"{max_force:.2f} N"],
            ["Final Displacement", f"{effective_disp:.2f} mm"],
            ["Tensile Strength", f"{max_stress:.4f} N/mm²"],
            ["Maximum Strain", f"{max_strain_pct:.2f} %"],
        ]

        summary_table = Table(summary_data, colWidths=[180, 340])
        summary_table.setStyle(TableStyle([
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('BACKGROUND', (0, 0), (-1, 0), colors.whitesmoke),
            ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 0), (-1, -1), 9),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(summary_table)
        elements.append(Spacer(1, 0.15 * inch))

        # ---------- Graphs (if provided) ----------
        graphs = data.get('graphs') or {}

        def add_graph_from_dataurl(label, data_url):
            if not data_url:
                return
            try:
                header, b64data = data_url.split(',', 1)
                img_bytes = base64.b64decode(b64data)
                img_buffer = io.BytesIO(img_bytes)
                elements.append(Paragraph(label, heading_style))
                img = Image(img_buffer, width=5.5 * inch, height=2.3 * inch)
                elements.append(img)
                elements.append(Spacer(1, 0.12 * inch))
            except Exception as e:
                print(f"Error decoding graph image: {e}")

        if graphs:
            add_graph_from_dataurl("Force vs Displacement", graphs.get('force_disp'))
            add_graph_from_dataurl("Stress vs Strain", graphs.get('stress_strain'))

        # Build PDF
        doc.build(elements)
        buffer.seek(0)

        # ---------- Save PDF to disk (robust write) ----------
        os.makedirs('reports', exist_ok=True)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        safe_name = f"Report_{timestamp}.pdf"
        file_path = os.path.join('reports', safe_name)

        # Ensure buffer is at start and write full bytes reliably
        buffer.seek(0)
        try:
            with open(file_path, 'wb') as f:
                f.write(buffer.getvalue())
        except Exception as e:
            print(f"Error saving PDF to disk: {e}")
            # As a fallback send in-memory PDF directly (won't be saved)
            buffer.seek(0)
            return send_file(
                io.BytesIO(buffer.getvalue()),
                mimetype='application/pdf',
                as_attachment=True,
                download_name=safe_name
            )

        # Quick sanity check: ensure file exists and non-empty
        try:
            size = os.path.getsize(file_path)
            print(f"Saved report to {file_path} ({size} bytes)")
            if size == 0:
                raise RuntimeError("Saved PDF is empty")
        except Exception as e:
            print(f"Warning: saved PDF seems invalid: {e}")
            # Fallback to returning buffer in-memory
            buffer.seek(0)
            return send_file(
                io.BytesIO(buffer.getvalue()),
                mimetype='application/pdf',
                as_attachment=True,
                download_name=safe_name
            )

        # ---------- Save record in DB and try to add useful metadata columns if missing ----------
        try:
            with get_db() as conn:
                cur = conn.cursor()
                # Ensure columns exist in reports table; add if missing
                cur.execute("PRAGMA table_info(reports)")
                cols = [r['name'] for r in cur.fetchall()]

                # Add helpful columns if not present (safe in SQLite: only ADD COLUMN)
                needed_columns = {
                    'file_path': 'TEXT',
                    'duration': 'TEXT',
                    'final_force': 'REAL',
                    'final_displacement': 'REAL',
                    'max_force': 'REAL',
                    'max_stress': 'REAL',
                    'max_strain_pct': 'REAL'
                }
                for col_name, col_type in needed_columns.items():
                    if col_name not in cols:
                        try:
                            cur.execute(f"ALTER TABLE reports ADD COLUMN {col_name} {col_type}")
                        except Exception:
                            # ignore if cannot add (older schema or permissions)
                            pass

                # Insert record with metadata
                cur.execute('''
                    INSERT INTO reports (user_id, material_type, created_at, file_path, duration, final_force, final_displacement, max_force, max_stress, max_strain_pct)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    user_id,
                    material_type,
                    datetime.now().isoformat(),
                    file_path,
                    duration,
                    final_force,
                    final_displacement,
                    max_force,
                    max_stress,
                    max_strain_pct
                ))
                conn.commit()
        except Exception as db_e:
            # Don't fail the whole response if DB metadata save fails — still return PDF
            print("Warning: failed to save report metadata to DB:", db_e)

        # Return the generated PDF file as response (download)
        return send_file(
            file_path,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=safe_name
        )

    except Exception as e:
        print("Error in generate_report:", e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/reports/list', methods=['GET'])
@login_required
def list_reports():
    user_id = session.get('user_id')
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    try:
        with get_db() as conn:
            cursor = conn.cursor()

            # Return the useful columns including file_path and metadata if present
            if start_date and end_date:
                # Use DATE(created_at) so records created anytime during the selected days are included.
                cursor.execute('''
                    SELECT id, material_type, created_at,
                           COALESCE(file_path, '') AS file_path,
                           COALESCE(duration, '') AS duration,
                           COALESCE(final_force, 0.0) AS final_force,
                           COALESCE(final_displacement, 0.0) AS final_displacement,
                           COALESCE(max_force, 0.0) AS max_force,
                           COALESCE(max_stress, 0.0) AS max_stress,
                           COALESCE(max_strain_pct, 0.0) AS max_strain_pct
                    FROM reports
                    WHERE user_id = ?
                      AND DATE(created_at) BETWEEN DATE(?) AND DATE(?)
                    ORDER BY created_at DESC
                    LIMIT 50
                ''', (user_id, start_date, end_date))
            else:
                cursor.execute('''
                    SELECT id, material_type, created_at,
                           COALESCE(file_path, '') AS file_path,
                           COALESCE(duration, '') AS duration,
                           COALESCE(final_force, 0.0) AS final_force,
                           COALESCE(final_displacement, 0.0) AS final_displacement,
                           COALESCE(max_force, 0.0) AS max_force,
                           COALESCE(max_stress, 0.0) AS max_stress,
                           COALESCE(max_strain_pct, 0.0) AS max_strain_pct
                    FROM reports
                    WHERE user_id = ?
                    ORDER BY created_at DESC
                    LIMIT 50
                ''', (user_id,))

            reports_list = [dict(row) for row in cursor.fetchall()]

        return jsonify({'reports': reports_list}), 200

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500



@app.route('/api/reports/download/<int:report_id>', methods=['GET'])
@login_required
def download_report(report_id):
    user_id = session.get('user_id')

    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT * FROM reports 
                WHERE id = ? AND user_id = ?
            ''', (report_id, user_id))

            row = cursor.fetchone()

        if not row:
            return jsonify({'error': 'Report not found'}), 404

        report = dict(row)

        # If we have a saved file_path and file exists on disk -> serve it
        file_path = report.get('file_path') or ''
        if file_path and os.path.exists(file_path):
            try:
                size = os.path.getsize(file_path)
                print(f"download_report: found file {file_path} size={size}")
                if size > 0:
                    return send_file(
                        file_path,
                        mimetype='application/pdf',
                        as_attachment=True,
                        download_name=os.path.basename(file_path)
                    )
                else:
                    print("download_report: file exists but size is 0, rebuilding fallback PDF")
            except Exception as e:
                print(f"download_report: error checking file: {e}")

        # Fallback: build a small PDF using metadata so user doesn't get an empty file
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=0.5*inch, bottomMargin=0.5*inch)
        elements = []

        styles = getSampleStyleSheet()
        elements.append(Paragraph(f"Test Report - {report.get('material_type', 'Unknown')}", styles['Heading1']))
        elements.append(Spacer(1, 0.15*inch))

        created_at = report.get('created_at', '')
        elements.append(Paragraph(f"<b>Created:</b> {created_at}", styles['Normal']))
        elements.append(Spacer(1, 0.1*inch))

        # Add summary metadata if available
        meta_rows = []
        if report.get('duration'):
            meta_rows.append(['Duration', str(report.get('duration'))])
        if 'final_force' in report:
            try:
                meta_rows.append(['Final Force', f"{float(report.get('final_force', 0.0)):.2f} N"])
            except Exception:
                pass
        if 'final_displacement' in report:
            try:
                meta_rows.append(['Final Displacement', f"{float(report.get('final_displacement', 0.0)):.2f} mm"])
            except Exception:
                pass
        if 'max_force' in report:
            try:
                meta_rows.append(['Max Force', f"{float(report.get('max_force', 0.0)):.2f} N"])
            except Exception:
                pass
        if 'max_stress' in report:
            try:
                meta_rows.append(['Max Stress', f"{float(report.get('max_stress', 0.0)):.6f} N/mm²"])
            except Exception:
                pass
        if 'max_strain_pct' in report:
            try:
                meta_rows.append(['Max Strain', f"{float(report.get('max_strain_pct', 0.0)):.2f} %"])
            except Exception:
                pass

        if meta_rows:
            t = Table(meta_rows, colWidths=[180, 340])
            t.setStyle(TableStyle([
                ('GRID', (0,0), (-1,-1), 0.5, colors.grey),
                ('FONTNAME', (0,0), (-1,-1), 'Helvetica'),
                ('FONTSIZE', (0,0), (-1,-1), 9),
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE')
            ]))
            elements.append(t)
        else:
            elements.append(Paragraph("No detailed metadata stored for this report.", styles['Normal']))

        doc.build(elements)
        buffer.seek(0)

        return send_file(
            buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f"Report_{report_id}.pdf"
        )

    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500


# ==================== WEBSOCKET EVENTS ====================

@socketio.on('connect')
def handle_connect():
    print('Client connected')
    emit('connected', {'data': 'Connected to server'})


@socketio.on('disconnect')
def handle_disconnect():
    print('Client disconnected')


# ==================== HELPER FUNCTIONS ====================

def create_alert(title, description, alert_type='info'):
    alert = {
        'id': len(alerts) + 1,
        'title': title,
        'description': description,
        'timestamp': datetime.now().isoformat(),
        'type': alert_type
    }
    alerts.append(alert)
    socketio.emit('new_alert', alert)
    return alert


# ==================== ERROR HANDLERS ====================

@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def internal_error(error):
    return jsonify({'error': 'Internal server error'}), 500


# ==================== MAIN ====================

if __name__ == '__main__':
    os.makedirs('templates', exist_ok=True)

    # Initialize database
    init_database()

    print("=" * 80)
    print("   TENSILE TESTING MACHINE - COMPLETE BACKEND WITH DATABASE")
    print("=" * 80)
    print("\n🚀 Server starting...\n")
    print("💾 DATABASE:")
    print(f"   ├─ SQLite Database: {DATABASE}")
    print("   ├─ Users table ✓")
    print("   ├─ Specifications table ✓")
    print("   ├─ Test sessions table ✓")
    print("   ├─ Reports table ✓")
    print("   └─ User settings table ✓")
    print("\n📄 WEB PAGES:")
    print("   ├─ Login:         http://localhost:5000/login")
    print("   ├─ Specification: http://localhost:5000/specification")
    print("   ├─ Readings:      http://localhost:5000/readings (with LED indicators)")
    print("   ├─ Notifications: http://localhost:5000/notifications")
    print("   └─ Settings:      http://localhost:5000/settings")
    print("\n🔐 AUTHENTICATION API:")
    print("   ├─ POST /api/auth/register      - Register new user (saved to DB)")
    print("   ├─ POST /api/auth/login         - Login user (fetch from DB)")
    print("   ├─ POST /api/auth/check-email   - Check if email exists in DB")
    print("   └─ GET  /api/auth/user          - Get current user from session")
    print("\n⚙️  SETTINGS API (Database Backed):")
    print("   ├─ GET  /api/settings           - Get all settings from DB")
    print("   ├─ POST /api/settings           - Update settings in DB")
    print("   ├─ GET  /api/settings/theme     - Get theme preference from DB")
    print("   └─ POST /api/settings/theme     - Set theme preference in DB")
    print("\n📊 TEST & SENSOR API (Database Backed):")
    print("   ├─ POST /api/test/start         - Start test (save to DB)")
    print("   ├─ POST /api/test/stop          - Stop test (update DB)")
    print("   ├─ GET  /api/test/status        - Get test status")
    print("   ├─ GET  /api/test/sessions      - Get test sessions from DB")
    print("   ├─ GET  /api/sensor/data        - Get sensor data")
    print("   └─ POST /api/sensor/data        - Receive sensor data from ESP32")
    print("\n🚨 DETECTION FEATURES:")
    print("   ├─ ✅ Overload Detection (>1000N)")
    print("   ├─ ✅ Material Break Detection (strain >100%)")
    print("   ├─ ✅ Buzzer Control")
    print("   ├─ ✅ LED Status Indicators (Red/Yellow/Green)")
    print("   └─ ✅ Real-time Alerts")
    print("\n📝 REPORT GENERATION (Database Backed):")
    print("   ├─ POST /api/reports/generate   - Generate PDF report (save to DB)")
    print("   ├─ GET  /api/reports/list       - List reports from DB by date")
    print("   └─ GET  /api/reports/download   - Download specific report from DB")
    print("\n✨ KEY FEATURES:")
    print("   ├─ ✅ Persistent user accounts in SQLite database")
    print("   ├─ ✅ Login data stored and fetched from database")
    print("   ├─ ✅ All specifications saved to database")
    print("   ├─ ✅ Test sessions recorded in database")
    print("   ├─ ✅ User settings persisted per user")
    print("   └─ ✅ Reports tracked in database")
    print("\n" + "=" * 80)
    print("✅ Server is ready! Access: http://localhost:5000")
    print(f"💾 Database file: {DATABASE}")
    print("🔄 All user data persists across sessions\n")

    socketio.run(app, host='0.0.0.0', port=5000, debug=True, allow_unsafe_werkzeug=True)
