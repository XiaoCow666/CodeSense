"""
身份验证和认证功能模块
"""
import hmac
import os
from functools import wraps
from flask import flash, g, jsonify, redirect, url_for, request
from flask_login import current_user, login_required as flask_login_required
from sqlalchemy import inspect as sqlalchemy_inspect
from werkzeug.security import generate_password_hash, check_password_hash


def hash_password(password):
    """使用werkzeug的安全哈希函数对密码进行哈希处理"""
    return generate_password_hash(password)


def verify_password(password_hash, password):
    """验证密码是否匹配"""
    return check_password_hash(password_hash, password)


# 注意：不再需要login_required装饰器，直接使用flask_login的login_required
# 但为了向后兼容，我们保留一个同名的函数
login_required = flask_login_required


def prefers_json_response():
    return (
        'api' in request.path.split('/')
        or request.is_json
        or request.accept_mimetypes.best_match(['text/html', 'application/json']) == 'application/json'
    )


def api_auth_error(message, status):
    return jsonify({'error': 'authentication_required' if status == 401 else 'forbidden',
                    'message': message}), status


def _authorization_user():
    """Return an attached principal for authorization checks.

    A long-lived streaming response can finish a database transaction while a
    second request from the same browser is already being dispatched.  In
    that narrow overlap Flask-Login may still expose the previous, detached
    ORM instance.  Reload it before reading role fields so authorization never
    relies on stale or unusable state.
    """

    user = current_user._get_current_object()
    if not getattr(user, 'is_authenticated', False):
        return None
    try:
        state = sqlalchemy_inspect(user)
        detached = state.detached
    except Exception:
        # Non-ORM principals keep their own bounded authentication contract.
        return user
    if not detached:
        return user

    from models import User, db

    identity = state.identity[0] if state.identity else None
    if identity is None:
        return None
    fresh = db.session.get(User, identity)
    if fresh is None:
        return None
    g._login_user = fresh
    return fresh


def redirect_if_logged_in(f):
    """如果用户已登录，则重定向到主页的装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        # 使用Flask-Login的current_user检查是否已登录
        if current_user.is_authenticated:
            flash('您已登录')
            return redirect(url_for('main.home'))
        return f(*args, **kwargs)
    return decorated_function


def admin_required(f):
    """检查用户是否是管理员的装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = _authorization_user()
        # 首先确保用户已登录
        if user is None:
            if prefers_json_response():
                return api_auth_error('请先登录', 401)
            flash('请先登录')
            return redirect(url_for('auth.login'))
        
        # 检查是否是管理员
        if not user.is_admin:
            if prefers_json_response():
                return api_auth_error('需要管理员权限', 403)
            flash('需要管理员权限')
            return redirect(url_for('main.home'))
        return f(*args, **kwargs)
    return decorated_function


def admin_password_required(f):
    """检查管理员密码是否正确的装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        admin_password = request.form.get('admin_password')
        if not admin_password or not validate_admin_password(admin_password):
            flash('管理员密码错误')
            return redirect(url_for('auth.register'))
        return f(*args, **kwargs)
    return decorated_function


def validate_admin_password(password):
    """验证管理员密码是否正确"""
    admin_password = os.environ.get('ADMIN_PASSWORD')
    # 未配置管理员口令时必须拒绝，而不是回退到公开可猜的默认值。
    return bool(
        admin_password
        and isinstance(password, str)
        and hmac.compare_digest(password, admin_password)
    )





def admin_or_teacher_required(f):
    """检查用户是否是管理员或教师的装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = _authorization_user()
        if user is None:
            if prefers_json_response():
                return api_auth_error('请先登录', 401)
            flash('请先登录', 'warning')
            return redirect(url_for('auth.login', next=request.url))
        
        if not (user.is_admin or user.is_teacher):
            if prefers_json_response():
                return api_auth_error('需要管理员或教师权限', 403)
            flash('您没有权限访问此页面', 'danger')
            return redirect(url_for('main.home'))
        return f(*args, **kwargs)
    return decorated_function

def teacher_required(f):
    """检查用户是否是教师的装饰器 (管理员默认拥有此权限)"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = _authorization_user()
        if user is None:
            if prefers_json_response():
                return api_auth_error('请先登录', 401)
            flash('请先登录', 'warning')
            return redirect(url_for('auth.login', next=request.url))
        
        # 允许教师和管理员访问
        if not (user.is_teacher or user.is_admin):
            if prefers_json_response():
                return api_auth_error('需要教师权限', 403)
            flash('您没有权限访问此页面，需要教师身份', 'danger')
            return redirect(url_for('main.home'))
        return f(*args, **kwargs)
    return decorated_function


def student_required(f):
    """Restrict student-learning endpoints to real student accounts."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = _authorization_user()
        if user is None:
            if prefers_json_response():
                return api_auth_error('请先登录', 401)
            flash('请先登录', 'warning')
            return redirect(url_for('auth.login', next=request.url))

        if getattr(user, 'usertype', None) != '学生':
            if prefers_json_response():
                return api_auth_error('该功能仅对学生账号开放', 403)
            flash('该功能仅对学生账号开放', 'danger')
            return redirect(url_for('main.home'))
        return f(*args, **kwargs)
    return decorated_function


