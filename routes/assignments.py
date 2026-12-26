"""
作业相关路由
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, Response, current_app, jsonify, abort, send_file
from flask_login import current_user
from models import (
    SubmissionEvent,
    db,
    User,
    Assignment,
    Submission,
    SystemLog,
    AssignmentThinkingPreset,
    AssignmentKnowledgePoint,
    KnowledgePointScore,
    ThinkingSession,
)
from forms import AssignmentForm, SubmissionForm
from utils.auth import (
    login_required,
    admin_required,
    teacher_required,
    admin_or_teacher_required,
    student_required,
)
from utils.access import (
    assignment_target_class_filter,
    authoritative_class_name,
    can_access_assignment,
    can_access_submission,
    can_manage_assignment,
    managed_classes as accessible_classes,
)
from utils.code_evaluator import evaluate_cpp_code
from tasks.submission_tasks import evaluate_submission_async
from services.demo_database import current_demo_run_id
from services.thinking_preset import student_status
from services.demo_experience import ensure_demo_guided_preset, is_demo_guided_assignment
from services.learning_capture import (
    LearningCaptureConflict,
    fail_unstarted_submission_evaluation,
    record_submission,
    record_submission_acceptance,
    submission_evaluation_started,
)
from services.submission_reviews import (
    REVIEW_STATUS_LABELS,
    REVIEW_STATUS_OPTIONS,
    ReviewPermissionError,
    ReviewStatusError,
    ReviewValidationError,
    add_review_message,
    can_access_submission_review,
    list_review_queue,
    create_review_request,
    get_ai_feedback_signal,
    get_review_summaries,
    get_submission_review,
    review_notification_recipients,
    save_ai_feedback_signal,
    transition_review,
)
from services.notifications import create_notification
from services.knowledge_evidence import build_knowledge_evidence_view
from services.knowledge_rag import retrieve_assignment_knowledge
from services.assignment_learning_resources import (
    list_assignment_learning_resources,
    list_assignment_resource_revisions,
    save_assignment_learning_resource,
    withdraw_assignment_learning_resource,
    withdraw_assignment_resources_for_codes,
)
from io import BytesIO, StringIO
import csv
from sqlalchemy import desc, func, or_, select
import traceback  # 添加traceback模块
import os
import json
from datetime import datetime
from utils.sse import sse_event, sse_response, wants_sse
from utils.export_safety import safe_export_cell
from utils.scoring import display_submission_ai_feedback, normalize_submission_score, normalized_submission_score_sql

assignments = Blueprint('assignments', __name__)

class InMemoryPagination:
    """内存分页辅助类，行为与 Flask-SQLAlchemy Pagination 保持一致"""
    def __init__(self, items, page, per_page):
        self.total = len(items)
        self.page = page
        self.per_page = per_page
        self.items = items[(page - 1) * per_page : page * per_page]
        
        self.has_prev = page > 1
        self.prev_num = page - 1
        self.has_next = (page * per_page) < self.total
        self.next_num = page + 1
        self.pages = (self.total + per_page - 1) // per_page

    def iter_pages(self, left_edge=2, left_current=2, right_current=5, right_edge=2):
        last = 0
        for num in range(1, self.pages + 1):
            if (
                num <= left_edge
                or (num >= self.page - left_current and num <= self.page + right_current)
                or num > self.pages - right_edge
            ):
                if last + 1 != num:
                    yield None
                yield num
                last = num

    def __iter__(self):
        return iter(self.items)

    def __bool__(self):
        return len(self.items) > 0


def _assignment_knowledge_evidence(assignment_id, *, audience="student"):
    """Build a safe page view without letting knowledge failures block pages."""

    try:
        retrieval = retrieve_assignment_knowledge(assignment_id, query="")
    except Exception:
        # The retriever already has its own safe fallback.  This boundary also
        # protects legacy/injected implementations without logging page data.
        current_app.logger.error(
            "assignment knowledge evidence unavailable assignment_id=%s",
            assignment_id,
        )
        retrieval = {
            "status": "unavailable",
            "evidence": [],
            "metrics": {
                "candidate_count": 0,
                "hit_count": 0,
                "indexed_chunk_count": 0,
                "retrieval_latency_ms": 0.0,
                "retrieval_mode": "unavailable",
            },
            "fallback": {
                "code": "KNOWLEDGE_RETRIEVAL_UNAVAILABLE",
                "message": "知识证据暂时不可用。",
            },
        }
    return build_knowledge_evidence_view(retrieval, audience=audience)

@assignments.route('/assignments/generate', methods=['POST'])
@login_required
@admin_or_teacher_required
def generate_assignment():
    """根据简短提示智能生成作业题目和描述"""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求数据格式不正确'}), 400
    prompt = data.get('prompt', '')
    if not isinstance(prompt, str):
        return jsonify({'error': '提示词格式不正确'}), 400
    prompt = prompt.strip()
    if len(prompt) > 4000:
        return jsonify({'error': '提示词不能超过 4000 个字符'}), 413
    
    if not prompt:
        return jsonify({'error': '提示词不能为空'}), 400
        
    try:
        # 作业生成也必须走共享客户端，才能复用 provider failover、重试、
        # 并发上限和熔断；此前这里自行 new OpenAI，网络一抖就直接 500。
        from services.llm_client import SharedLLMClient
        client = SharedLLMClient()
        if not client.is_available():
            return jsonify({'error': '系统未配置AI大模型接口，无法使用智能生成功能'}), 501

        system_prompt = '''你是一个资深的计算机科学教授。你需要根据用户的简短提示，扩充并生成一道相对完整的编程或算法作业题。
请以 JSON 格式返回，确保可以被程序解析。JSON必须包含两个字段：
1. "title": 题目名称（字符串）
2. "description": 题目的详细描述（支持Markdown，包含题目背景、输入限制、输出格式要求，以及示例输入和输出）。千万不要在JSON外附加任何解释文本。'''

        def call_model(stream=False):
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"请针对这个主题生成一道编程题：{prompt}"}
            ]
            if stream:
                return client.chat_stream(
                    messages,
                    temperature=0.7,
                    max_tokens=1200,
                    request_kind="batch",
                )
            return client.chat(
                messages,
                temperature=0.7,
                max_tokens=1200,
                request_kind="batch",
            )

        def parse_result(result_content):
            if "```json" in result_content:
                json_str = result_content.split("```json", 1)[1].split("```", 1)[0].strip()
            elif "```" in result_content:
                json_str = result_content.split("```", 1)[1].split("```", 1)[0].strip()
            else:
                json_str = result_content.strip()
            return json.loads(json_str)

        def normalize_result(result_json):
            if not isinstance(result_json, dict):
                raise ValueError('AI返回的数据格式不正确')
            title = result_json.get('title', '')
            description = result_json.get('description', '')
            if not isinstance(title, str) or not isinstance(description, str):
                raise ValueError('AI返回的题目字段格式不正确')
            title = title.strip()
            description = description.strip()
            if not title or len(title) > 100:
                raise ValueError('AI返回的题目标题无效')
            if len(description) > 20000:
                raise ValueError('AI返回的题目描述过长')
            return {
                'success': True,
                'title': title,
                'description': description,
            }

        def chunk_content(chunk):
            if isinstance(chunk, str):
                return chunk
            choices = getattr(chunk, 'choices', None)
            if choices is None and isinstance(chunk, dict):
                choices = chunk.get('choices')
            if not choices:
                return ''
            first = choices[0]
            delta = getattr(first, 'delta', None)
            if delta is None and isinstance(first, dict):
                delta = first.get('delta') or {}
            content = getattr(delta, 'content', None)
            if content is None and isinstance(delta, dict):
                content = delta.get('content')
            return str(content or '')

        if wants_sse():
            def stream_assignment():
                yield sse_event({'type': 'start', 'message': '正在生成作业题目...'})
                parts = []
                try:
                    response = call_model(stream=True)
                    for chunk in response:
                        content = chunk_content(chunk)
                        if content:
                            parts.append(content)
                            yield sse_event({'type': 'delta', 'content': content})
                    raw_content = ''.join(parts).strip()
                    if not raw_content:
                        yield sse_event({
                            'type': 'error',
                            'error': 'AI_EMPTY_RESPONSE',
                            'message': 'AI服务暂时不可用，请稍后重试',
                        })
                        return
                    result = normalize_result(parse_result(raw_content))
                    yield sse_event({
                        'type': 'done',
                        'done': True,
                        **result,
                        'result': result,
                    })
                except Exception as stream_error:
                    current_app.logger.exception('流式生成作业失败')
                    yield sse_event({
                        'type': 'error',
                        'error': 'ASSIGNMENT_GENERATION_FAILED',
                        'message': '生成失败，请重试',
                    })

            return sse_response(stream_assignment())

        response = call_model(stream=False)
        result_content = response or ''
        if not result_content.strip():
            return jsonify({'error': 'AI服务暂时不可用，请稍后重试'}), 503
        try:
            result = normalize_result(parse_result(result_content))
        except Exception as json_err:
            current_app.logger.exception('解析 AI 产生的作业 JSON 失败')
            return jsonify({'error': "AI返回格式有误，请重试"}), 500

        return jsonify(result)
    except Exception:
        current_app.logger.exception('智能生成作业失败')
        return jsonify({'error': '生成失败，请稍后重试'}), 500



@assignments.route('/assignments')
@login_required
def manage_assignments():
    """显示作业列表"""
    try:
        per_page = 10  # 每页显示的题目数量
        page = request.args.get('page', 1, type=int)  # 获取当前页码，默认为1
        search_term = request.args.get('search', '')  # 获取搜索关键词
        sort_by = request.args.get('sort_by', 'id')  # 获取排序字段，默认为id
        sort_order = request.args.get('sort_order', 'asc')  # 获取排序顺序，默认为升序
        
        current_app.logger.debug('作业列表请求: page=%s, sort_by=%s', page, sort_by)
        
        # 构建查询。学生只能看到被明确布置到自己班级的作业；旧版
        # ``LIKE %班级名%`` 会把相似班级一起带出来。
        query = Assignment.query
        if current_user.usertype == '学生':
            class_name = authoritative_class_name(current_user)
            if not class_name:
                query = query.filter(db.false())
            else:
                query = query.filter(assignment_target_class_filter(class_name))
        
        # 添加排序逻辑
        if sort_by == 'id':
            if sort_order == 'asc':
                query = query.order_by(Assignment.id.asc())
            else:
                query = query.order_by(Assignment.id.desc())
        elif sort_by == 'title':
            if sort_order == 'asc':
                query = query.order_by(Assignment.title.asc())
            else:
                query = query.order_by(Assignment.title.desc())
        elif sort_by == 'count':
            if sort_order == 'asc':
                query = query.order_by(Assignment.count.asc())
            else:
                query = query.order_by(Assignment.count.desc())
        elif sort_by == 'average_score':
            average_score_for_sort = select(func.avg(normalized_submission_score_sql(
                Submission.score, Submission.submitted_at,
            ))).where(Submission.assignment_id == Assignment.id).scalar_subquery()
            if sort_order == 'asc':
                query = query.order_by(average_score_for_sort.asc())
            else:
                query = query.order_by(average_score_for_sort.desc())
        
        # 添加搜索条件
        if search_term:
            query = query.filter(
                db.or_(
                    Assignment.title.ilike(f'%{search_term}%'),
                    Assignment.description.ilike(f'%{search_term}%')
                )
            )
        
        # 获取分页的作业列表
        print("正在获取作业列表...")
        assignment_list = query.paginate(page=page, per_page=per_page, error_out=False)
        assignment_ids = [assignment.id for assignment in assignment_list.items]
        assignment_average_scores = {}
        if assignment_ids:
            normalized_score = normalized_submission_score_sql(
                Submission.score, Submission.submitted_at,
            )
            assignment_average_scores = dict(db.session.query(
                Submission.assignment_id, func.avg(normalized_score),
            ).filter(
                Submission.assignment_id.in_(assignment_ids),
                Submission.score.isnot(None),
            ).group_by(Submission.assignment_id).all())
        print(f"获取到 {len(assignment_list.items)} 个作业")
        
        # 获取统计信息
        total_submissions = Submission.query.count()
        student_count = db.session.query(db.func.count(db.distinct(Submission.student_id))).scalar() or 0
        
        # 根据用户类型展示不同视图
        usertype = current_user.usertype
        print(f"用户类型: {usertype}")
        
        if usertype == '管理员':
            print("显示管理员视图")
            return render_template(
                'assignments.html', 
                assignments=assignment_list,
                assignment_average_scores=assignment_average_scores,
                total_submissions=total_submissions,
                student_count=student_count,
                search_term=search_term,
                sort_by=sort_by,
                sort_order=sort_order
            )
        elif usertype == '教师':
            print("显示教师视图 - 重定向到教师作业管理")
            return redirect(url_for('assignments.teacher_assignments'))
        else:
            # 对于学生用户，获取每个作业的最高得分
            student_id = current_user.student_id
            print(f"学生ID: {student_id}")
            
            if not student_id:
                flash('会话已过期，请重新登录')
                return redirect(url_for('auth.login'))
            
            print("获取每个作业的最高得分...")
            # 优化：使用单次查询获取所有作业的最高分，避免 N+1 问题
            assignment_ids = [a.id for a in assignment_list.items]
            if assignment_ids:
                # 子查询：获取每个作业该学生的最高分
                max_scores_subquery = db.session.query(
                    Submission.assignment_id,
                    func.max(normalized_submission_score_sql(
                        Submission.score, Submission.submitted_at,
                    )).label('max_score')
                ).filter(
                    Submission.student_id == student_id,
                    Submission.assignment_id.in_(assignment_ids)
                ).group_by(Submission.assignment_id).subquery()

                # 主查询：连接获取结果
                max_scores_query = db.session.query(
                    max_scores_subquery.c.assignment_id,
                    max_scores_subquery.c.max_score
                )
                max_scores_dict = {row.assignment_id: row.max_score for row in max_scores_query.all()}

                # 分配分数
                for assignment in assignment_list.items:
                    assignment.max_student_score = max_scores_dict.get(assignment.id, 0)
            else:
                for assignment in assignment_list.items:
                    assignment.max_student_score = 0
            
            print("渲染学生作业视图...")
            return render_template(
                's_assignments.html', 
                assignments=assignment_list,
                search_term=search_term,
                sort_by=sort_by,
                sort_order=sort_order
            )
    except Exception:
        current_app.logger.exception('访问作业列表失败 actor_id=%s', current_user.student_id)
        flash('访问题库时出错，请稍后重试。', 'danger')
        return redirect(url_for('main.home'))


@assignments.route('/add_assignment', methods=['GET', 'POST'])
@login_required
@admin_required
def add_assignment():
    """添加新作业"""
    form = AssignmentForm()
    
    if form.validate_on_submit():
        # 检查作业ID是否已存在
        assignment_id = form.assignment_id.data
        existing_assignment = Assignment.query.get(assignment_id)
        
        if existing_assignment:
            flash('该作业ID已存在，请使用其他ID', 'danger')
            return render_template('add_assignment.html', form=form)
        
        # 创建新作业
        new_assignment = Assignment(
            id=assignment_id,
            title=form.title.data,
            description=form.description.data,
            due_date=form.due_date.data,
            total_score=0,
            average_score=0.0,
            count=0
        )
        
        try:
            db.session.add(new_assignment)
            db.session.commit()
            
            # 触发异步生成预设任务
            try:
                from utils.async_tasks import add_generate_preset_task
                add_generate_preset_task(new_assignment.id)
            except Exception as e:
                current_app.logger.error(f"触发预设生成任务失败: {e}")
            
            # 添加系统日志
            admin_id = current_user.student_id
            admin_user = User.query.get(admin_id)
            SystemLog.add_log(
                log_type='添加作业',
                content=f'管理员 {admin_user.username} 添加了新作业：{new_assignment.title} (ID: {new_assignment.id})',
                user_id=admin_id,
                icon='bi bi-file-earmark-plus'
            )
            
            flash('作业添加成功！', 'success')
            return redirect(url_for('assignments.manage_assignments'))
        except Exception:
            db.session.rollback()
            current_app.logger.exception('管理员添加作业失败 assignment_id=%s', assignment_id)
            flash('添加作业失败，请稍后重试。', 'danger')
    
    return render_template('add_assignment.html', form=form)


@assignments.route('/delete_assignment/<int:assignment_id>', methods=['POST'])
@login_required
@admin_or_teacher_required
def delete_assignment(assignment_id):
    """删除作业 (仅限管理员或作业创建者)"""
    assignment_to_delete = Assignment.query.get_or_404(assignment_id)
    assignment_title = assignment_to_delete.title
    
    # 权限检查：仅允许管理员或创建者删除
    is_admin = getattr(current_user, 'usertype', '') == '管理员'
    # 教师只能删除自己创建的作业；学生不可能通过伪造 creator_id 获得删除能力。
    is_creator = current_user.is_teacher and (
        assignment_to_delete.creator_id == current_user.student_id
    )
    
    if not (is_admin or is_creator):
        flash('您没有权限删除此作业', 'danger')
        return redirect(url_for('assignments.manage_assignments'))
    
    try:
        db.session.delete(assignment_to_delete)
        db.session.commit()
        
        # 添加系统日志
        user_id = current_user.student_id
        user_role = '管理员' if is_admin else '教师'
        SystemLog.add_log(
            log_type='删除作业',
            content=f'{user_role} {current_user.username} 删除了作业：{assignment_title} (ID: {assignment_id})',
            user_id=user_id,
            icon='bi bi-trash'
        )
        
        flash('作业已成功删除', 'success')
    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('删除作业失败 assignment_id=%s', assignment_id)
        flash('删除作业失败，请稍后重试。', 'danger')
    
    # 根据用户角色返回不同的列表页面
    if is_admin:
        return redirect(url_for('assignments.manage_assignments'))
    else:
        return redirect(url_for('assignments.teacher_assignments'))


@assignments.route('/view_assignment/<int:assignment_id>')
@login_required
def view_assignment(assignment_id):
    """查看作业详情，不包括代码提交功能"""
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_access_assignment(assignment, current_user):
        flash('您无权访问此作业', 'danger')
        return redirect(url_for('main.home'))

    usertype = current_user.usertype
    knowledge_audience = (
        'admin'
        if usertype == '管理员'
        else 'teacher'
        if usertype == '教师'
        else 'student'
    )
    knowledge_evidence = _assignment_knowledge_evidence(
        assignment.id,
        audience=knowledge_audience,
    )
    learning_resources = list_assignment_learning_resources(assignment.id)
    if usertype in ('管理员', '教师'):
        # 教师只能看到自己管理班级的提交；出题教师可以继续查看该题目的
        # 全部提交，便于维护自己发布的题目。
        visible_submissions = [
            submission for submission in Submission.query.filter_by(
                assignment_id=assignment_id
            ).all()
            if can_access_submission(submission, current_user)
        ]
        submission_count = len(visible_submissions)
        scores = [
            normalize_submission_score(s.score, s.submitted_at)
            for s in visible_submissions if s.score is not None
        ]
        score_distribution = {'0-59': 0, '60-79': 0, '80-100': 0}
        for score in scores:
            score = float(score)
            bucket = '80-100' if score >= 80 else '60-79' if score >= 60 else '0-59'
            score_distribution[bucket] += 1
        recent_submissions = sorted(
            visible_submissions,
            key=lambda submission: submission.submitted_at or datetime.min,
            reverse=True,
        )[:10]
        for submission in recent_submissions:
            submission.user = User.query.get(submission.student_id)

        progress_scope = None
        if usertype == '教师' and assignment.creator_id != current_user.student_id:
            progress_scope = [
                classroom.name for classroom in accessible_classes(current_user)
            ]

        return render_template(
            'assignment_detail.html',
            assignment=assignment,
            submission_count=submission_count,
            average_score=(sum(scores) / len(scores)) if scores else 0,
            student_count=len({s.student_id for s in visible_submissions}),
            score_distribution=score_distribution,
            recent_submissions=recent_submissions,
            class_progress=assignment.get_class_progress(progress_scope),
            usertype=usertype,
            knowledge_evidence=knowledge_evidence,
            learning_resources=learning_resources,
            knowledge_point_labels=KnowledgePointScore.KNOWLEDGE_POINTS,
        )

    student_id = current_user.student_id
    latest_submission = Submission.query.filter_by(
        student_id=student_id,
        assignment_id=assignment_id,
    ).order_by(desc(Submission.id)).first()
    student_submissions = Submission.query.filter_by(
        student_id=student_id,
        assignment_id=assignment_id,
    ).all()
    scores = [
        normalize_submission_score(s.score, s.submitted_at)
        for s in student_submissions if s.score is not None
    ]
    assignment_average_score = db.session.query(func.avg(normalized_submission_score_sql(
        Submission.score, Submission.submitted_at,
    ))).filter(Submission.assignment_id == assignment.id).scalar() or 0
    return render_template(
        'assignment_detail.html',
        assignment=assignment,
        latest_submission=latest_submission,
        submission_count=len(student_submissions),
        average_score=assignment_average_score,
        max_score=max(scores) if scores else 0,
        usertype=usertype,
        knowledge_evidence=knowledge_evidence,
        learning_resources=learning_resources,
        knowledge_point_labels=KnowledgePointScore.KNOWLEDGE_POINTS,
    )


@assignments.route('/submit/<int:assignment_id>', methods=['GET', 'POST'])
@login_required
@student_required
def submit_code(assignment_id):
    """提交代码"""
    # 获取作业详情
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_access_assignment(assignment, current_user):
        flash('您无权提交此作业', 'danger')
        return redirect(url_for('main.home'))
    
    # 获取用户最近的提交
    student_id = current_user.student_id
    if not student_id:
        flash('会话已过期，请重新登录')
        return redirect(url_for('auth.login'))

    if (
        current_user.usertype == '学生'
        and assignment.due_date
        and assignment.due_date < datetime.utcnow()
    ):
        flash('该作业已截止，不再接受新的提交。', 'warning')
        return redirect(
            url_for('assignments.view_assignment', assignment_id=assignment_id)
        )
        
    # 获取用户最近的提交及提交历史
    latest_submission = Submission.query.filter_by(
        student_id=student_id,
        assignment_id=assignment_id
    ).order_by(desc(Submission.id)).first()
    
    # 获取该作业的所有提交记录用于显示历史
    submissions = Submission.query.filter_by(
        student_id=student_id,
        assignment_id=assignment_id
    ).order_by(desc(Submission.submitted_at)).all()
    
    # 获取该作业的提交总数
    submission_count = Submission.query.filter_by(
        assignment_id=assignment_id
    ).count()
    knowledge_evidence = _assignment_knowledge_evidence(
        assignment.id,
        audience='student',
    )
    
    # 创建提交表单
    form = SubmissionForm()
    
    if form.validate_on_submit():
        # 获取用户提交的代码和语言
        code = form.code.data or ''
        language = (form.language.data or '').strip().lower()
        language_aliases = {'c++': 'cpp', 'c': 'cpp', 'py': 'python'}
        language = language_aliases.get(language, language)
        if language not in {'cpp', 'python', 'java'}:
            flash('不支持的编程语言。', 'danger')
            return render_template(
                'submit_code.html',
                form=form,
                assignment=assignment,
                latest_submission=latest_submission,
                submissions=submissions,
                submission_count=submission_count,
                knowledge_evidence=knowledge_evidence,
            )
        
        # 检查代码长度
        if len(code.strip()) < 10:
            flash('代码太短，请提交更完整的代码。', 'danger')
            return render_template(
                'submit_code.html',
                form=form,
                assignment=assignment,
                latest_submission=latest_submission,
                submissions=submissions,
                submission_count=submission_count,
                knowledge_evidence=knowledge_evidence,
            )
            
        try:
            # 1. 保存提交记录，设置状态为pending
            submission = Submission(
                student_id=student_id,
                assignment_id=assignment_id,
                code=code,
                language=language,
                status='pending'
            )
            submission, created = record_submission(
                submission,
                attempt_id=request.form.get('attempt_id') or None,
                request_id=(
                    request.form.get('capture_request_id') or request.form.get('request_id') or None
                ),
            )
            if created:
                record_submission_acceptance(submission.id)
            db.session.commit()
            if submission.status != 'pending' or submission_evaluation_started(submission.id):
                return redirect(url_for('assignments.evaluating_submission', submission_id=submission.id))
            
            # 2. 触发后台异步评测
            try:
                evaluate_submission_async(
                    current_app._get_current_object(), 
                    submission.id, 
                    assignment.title,
                    demo_run_id=current_demo_run_id(),
                )
                print(f"已为提交 {submission.id} 启动后台评测")
                
                # 跳转到等待评测页面
                return redirect(url_for('assignments.evaluating_submission', submission_id=submission.id))
            except Exception as async_err:
                print(f"启动异步评测失败: {async_err}")
                try:
                    fail_unstarted_submission_evaluation(
                        submission.id,
                        '后台评测启动失败，请稍后重试。',
                    )
                except Exception:
                    db.session.rollback()
                current_app.logger.exception(
                    '后台评测系统启动失败 submission_id=%s', submission.id
                )
                flash('后台评测系统启动失败，请稍后重试。', 'danger')
                return redirect(url_for('assignments.submit_code', assignment_id=assignment_id))

        except LearningCaptureConflict as error:
            db.session.rollback()
            flash(str(error), 'warning')
            return redirect(url_for('assignments.submit_code', assignment_id=assignment_id))
        except Exception as e:
            db.session.rollback()
            print(f"处理提交时出错: {e}")
            traceback.print_exc()
            current_app.logger.exception('提交代码时出错 assignment_id=%s', assignment_id)
            flash('提交代码时出错，请稍后重试。', 'danger')
            return redirect(url_for('assignments.submit_code', assignment_id=assignment_id))
    
    return render_template(
        'submit_code.html',
        form=form,
        assignment=assignment,
        latest_submission=latest_submission,
        submissions=submissions,
        submission_count=submission_count,
        knowledge_evidence=knowledge_evidence,
    )

@assignments.route('/submission/<int:submission_id>/evaluating')
@login_required
def evaluating_submission(submission_id):
    """等待评测完成的过渡页面"""
    submission = Submission.query.get_or_404(submission_id)
    
    if not can_access_submission(submission, current_user):
        flash('您无权访问此提交。', 'danger')
        return redirect(url_for('main.home'))
        
    # 如果已经评测完成，直接跳转到详情页
    if submission.status == 'evaluated' or submission.status == 'failed':
        return redirect(url_for('assignments.view_submission', submission_id=submission_id))
        
    return render_template('submission_evaluating.html', submission=submission)


@assignments.route('/download_code/<int:submission_id>')
@login_required
def download_code(submission_id):
    """下载提交的代码"""
    try:
        submission = Submission.query.get_or_404(submission_id)
        
        if not can_access_submission(submission, current_user):
            flash('您无权下载该代码', 'danger')
            return redirect(url_for('main.home'))
        
        # 准备代码内容
        code_content = ""
        if submission.code is not None:
            # 处理不同编码的情况
            if isinstance(submission.code, bytes):
                # 尝试不同的编码方式
                encodings = ['utf-8', 'latin1', 'gbk', 'gb2312', 'gb18030', 'big5']
                decoded = False
                for encoding in encodings:
                    try:
                        code_content = submission.code.decode(encoding, errors='replace')
                        decoded = True
                        print(f"下载代码：成功使用 {encoding} 解码")
                        break
                    except Exception as e:
                        print(f"下载代码：使用 {encoding} 解码失败: {str(e)}")
                        continue
                
                if not decoded:
                    # 如果所有编码都失败，使用latin1作为最后的选择
                    code_content = submission.code.decode('latin1', errors='replace')
            else:
                code_content = submission.code
        
        # 移除可能的BOM标记
        if code_content.startswith('\ufeff'):
            code_content = code_content[1:]
        
        # 设置文件扩展名为.cpp
        file_ext = '.cpp'
        
        # 准备文件下载
        text_buffer = BytesIO(code_content.encode('utf-8', errors='replace'))
        
        # 设置响应头
        text_buffer.seek(0)
        response = Response(
            text_buffer,
            headers={'Content-Disposition': f'attachment; filename=submission_{submission_id}{file_ext}'},
            mimetype='text/plain'
        )
        
        return response
    except Exception:
        current_app.logger.exception(
            '下载代码失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        flash('下载代码时出错，请稍后重试。', 'danger')
        return redirect(url_for('assignments.view_submission', submission_id=submission_id))


@assignments.route('/student_assignments')
@login_required
@student_required
def student_assignments():
    """学生查看作业列表"""
    page = request.args.get('page', 1, type=int)
    search_term = request.args.get('search', '').strip()
    sort_by = request.args.get('sort', 'id')
    sort_order = request.args.get('order', 'desc')
    
    try:
        # 获取学生ID和班级
        student_id = current_user.student_id
        class_name = authoritative_class_name(current_user)
        
        if not student_id:
            flash('会话已过期，请重新登录', 'danger')
            return redirect(url_for('auth.login'))
        
        # 根据学生所在班级筛选作业
        if class_name:
            all_assignments = Assignment.query.filter(
                assignment_target_class_filter(class_name)
            ).all()
        else:
            all_assignments = []

        # 获取当前学生对所有作业的最高分与提交状态。学生列表页保持只读，
        # 不在 GET 请求中创建预设、重置状态或投递后台 AI 任务。
        assignment_max_scores = {}
        assignment_statuses = {}
        demo_run_id = current_demo_run_id()
        is_demo_session = bool(demo_run_id and getattr(current_user, 'is_demo', False))

        assignment_ids = [assignment.id for assignment in all_assignments]
        presets_by_assignment = {}
        if assignment_ids:
            presets_by_assignment = {
                preset.assignment_id: preset
                for preset in AssignmentThinkingPreset.query.filter(
                    AssignmentThinkingPreset.assignment_id.in_(assignment_ids)
                ).all()
            }
        max_scores_by_assignment = {}
        completed_guided_assignment_ids = set()
        if assignment_ids:
            max_score_rows = db.session.query(
                Submission.assignment_id,
                func.max(normalized_submission_score_sql(
                    Submission.score, Submission.submitted_at,
                )),
            ).filter(
                Submission.student_id == student_id,
                Submission.assignment_id.in_(assignment_ids),
            ).group_by(Submission.assignment_id).all()
            max_scores_by_assignment = {
                assignment_id: score for assignment_id, score in max_score_rows
            }
            completed_guided_assignment_ids = {
                assignment_id
                for assignment_id, in db.session.query(
                    ThinkingSession.assignment_id,
                ).filter(
                    ThinkingSession.student_id == student_id,
                    ThinkingSession.assignment_id.in_(assignment_ids),
                    ThinkingSession.status == 'completed',
                    or_(
                        ThinkingSession.stage3_completed.is_(True),
                        ThinkingSession.learning_path == 'custom_32',
                    ),
                ).distinct().all()
            }

        for a in all_assignments:
            a.guided_learning_completed = a.id in completed_guided_assignment_ids
            # 公开体验的预设只能在当前临时库中修复；正式账号的列表加载
            # 仍然是只读操作，预设生成由教师明确触发。
            preset = presets_by_assignment.get(a.id)
            a.is_guided_available = bool(
                (is_demo_session and is_demo_guided_assignment(a))
                or (not is_demo_session and preset is not None)
            )
            if is_demo_session:
                if is_demo_guided_assignment(a):
                    if (
                        not preset
                        or preset.status != 'ready'
                        or not preset.quiz_steps
                        or preset.quiz_steps.strip() == '[]'
                    ):
                        preset = ensure_demo_guided_preset(a)
                        db.session.commit()
            max_score = max_scores_by_assignment.get(a.id)
            if max_score is not None:
                assignment_max_scores[a.id] = max_score
                a.max_student_score = max_score
                if max_score >= 60:
                    assignment_statuses[a.id] = '已通过'
                else:
                    assignment_statuses[a.id] = '不及格'
            else:
                assignment_max_scores[a.id] = 0
                a.max_student_score = 0
                assignment_statuses[a.id] = '未提交'

        filtered_assignments = []
        is_llm_recommended = False
        
        if search_term:
            # 尝试大模型个性化推荐
            from services.llm_client import llm_client
            if llm_client.is_available() and len(all_assignments) > 0:
                try:
                    # 序列化作业列表（仅包含 ID, 标题, 描述前100字，以节省 token）
                    assignments_data = [
                        {
                            "id": a.id,
                            "title": a.title,
                            "desc": (a.description or '')[:100],
                            "my_score": assignment_max_scores[a.id],
                            "status": assignment_statuses[a.id]
                        }
                        for a in all_assignments
                    ]
                    
                    system_prompt = (
                        "你是一个智能作业推荐算法引擎。根据用户的搜索/练习需求（如'我想练排序'、'我分数低的作业'、'我没做过的题'），"
                        "从候选的编程作业列表中，挑选并排序最符合需求的作业，并输出它们的关联匹配度得分。\n\n"
                        "你需要以 JSON 数组格式返回结果，每个元素包含 'id' (整数) 和 'score' (0.0 到 10.0 的浮点数，"
                        "表示关联匹配度，10.0表示完美符合需求，0.0表示完全不相关)。只返回 JSON 块，不要包含任何解释文字。\n\n"
                        "示例输出：\n[\n  {\"id\": 101, \"score\": 9.5},\n  {\"id\": 102, \"score\": 1.2}\n]"
                    )
                    
                    user_prompt = f"用户搜索意图：'{search_term}'\n\n候选作业列表及个人进度：\n{json.dumps(assignments_data, ensure_ascii=False)}"
                    
                    messages = [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ]
                    
                    response = llm_client.chat(
                        messages, temperature=0.2, request_kind="interactive"
                    )
                    if response:
                        clean_res = response.strip()
                        if "```json" in clean_res:
                            clean_res = clean_res.split("```json")[1].split("```")[0].strip()
                        elif "```" in clean_res:
                            clean_res = clean_res.split("```")[1].split("```")[0].strip()
                        
                        recommendations = json.loads(clean_res)
                        scores = {item['id']: float(item['score']) for item in recommendations if 'id' in item and 'score' in item}
                        
                        # 过滤和打分
                        for a in all_assignments:
                            score = scores.get(a.id, 0.0)
                            # 如果标题或描述模糊匹配到了关键字，保证至少有 5 分的基础得分
                            if search_term.lower() in a.title.lower() or search_term.lower() in (a.description or '').lower():
                                score = max(score, 5.0)
                            
                            if score >= 4.0:
                                a.relevance_score = score
                                filtered_assignments.append(a)
                        
                        is_llm_recommended = True
                        current_app.logger.info(f"大模型推荐算法对搜索词 '{search_term}' 成功返回了 {len(filtered_assignments)} 个匹配结果")
                except Exception as llm_err:
                    current_app.logger.error(f"大模型个性化推荐搜索失败，退回传统模糊搜索: {llm_err}")
            
            # 如果大模型不可用，或者推荐结果解析失败/没有匹配结果，则使用传统的数据库/内存模糊搜索
            if not is_llm_recommended:
                for a in all_assignments:
                    if search_term.lower() in a.title.lower() or search_term.lower() in (a.description or '').lower():
                        a.relevance_score = 5.0
                        filtered_assignments.append(a)
        else:
            # 没有搜索词，展示全部
            filtered_assignments = all_assignments

        # 排序逻辑
        if search_term and is_llm_recommended:
            # 如果是有搜索词的大模型推荐，则默认按大模型相关度得分降序排序
            filtered_assignments.sort(key=lambda x: getattr(x, 'relevance_score', 0.0), reverse=True)
        else:
            # 否则，按用户选择的排序参数排序
            if sort_by == 'id':
                filtered_assignments.sort(key=lambda x: x.id, reverse=(sort_order == 'desc'))
            elif sort_by == 'title':
                filtered_assignments.sort(key=lambda x: x.title or '', reverse=(sort_order == 'desc'))
            elif sort_by == 'count':
                filtered_assignments.sort(key=lambda x: x.count or 0, reverse=(sort_order == 'desc'))
            elif sort_by == 'average_score':
                filtered_assignments.sort(key=lambda x: x.average_score or 0.0, reverse=(sort_order == 'desc'))
            else:
                filtered_assignments.sort(key=lambda x: x.id, reverse=True)

        # 进行分页 (per_page = 10)
        pagination = InMemoryPagination(filtered_assignments, page, 10)
        
        # 获取学生每个作业的最高分供渲染使用
        max_scores = {a.id: assignment_max_scores[a.id] for a in pagination.items}
        
        return render_template('s_assignments.html',
                               assignments=pagination,
                               max_scores=max_scores,
                               sort_by=sort_by,
                               sort_order=sort_order,
                               search_term=search_term,
                               is_llm_recommended=is_llm_recommended,
                               current_time=datetime.utcnow())
    except Exception:
        current_app.logger.exception(
            '获取学生作业列表失败 student_id=%s',
            current_user.student_id,
        )
        flash('获取学生作业列表时出错，请稍后重试。', 'danger')
        return redirect(url_for('main.home'))

@assignments.route('/view_submission/<int:submission_id>')
@login_required
def view_submission(submission_id):
    """查看提交详情"""
    try:
        submission = Submission.query.get_or_404(submission_id)
        
        if not can_access_submission(submission, current_user):
            flash('您无权查看此提交', 'danger')
            return redirect(url_for('main.home'))
        
        # 处理可能的编码问题
        try:
            if submission.code is not None:
                if isinstance(submission.code, bytes):
                    # 尝试不同的编码方式
                    encodings = ['utf-8', 'latin1', 'cp1252', 'gbk', 'gb2312', 'gb18030', 'big5']
                    decoded = False
                    for encoding in encodings:
                        try:
                            submission.code = submission.code.decode(encoding, errors='replace')
                            decoded = True
                            print(f"成功使用 {encoding} 解码代码内容")
                            break
                        except Exception as e:
                            print(f"使用 {encoding} 解码失败: {str(e)}")
                            continue
                    
                    if not decoded:
                        # 如果所有编码都失败，使用十六进制表示
                        submission.code = f"[代码内容是二进制数据: {submission.code.hex()[:100]}...]"
            else:
                submission.code = ""
        except Exception as e:
            print(f"解码代码内容时出错: {str(e)}")
            print(traceback.format_exc())
            submission.code = "[代码内容无法显示]"
            
        try:
            if submission.feedback is not None:
                if isinstance(submission.feedback, bytes):
                    # 尝试不同的编码方式
                    encodings = ['utf-8', 'latin1', 'cp1252', 'gbk', 'gb2312', 'gb18030', 'big5']
                    decoded = False
                    for encoding in encodings:
                        try:
                            submission.feedback = submission.feedback.decode(encoding, errors='replace')
                            decoded = True
                            print(f"成功使用 {encoding} 解码反馈内容")
                            break
                        except Exception as e:
                            print(f"使用 {encoding} 解码失败: {str(e)}")
                            continue
                    
                    if not decoded:
                        # 如果所有编码都失败，使用十六进制表示
                        submission.feedback = f"[反馈内容是二进制数据: {submission.feedback.hex()[:100]}...]"
            else:
                submission.feedback = ""
        except Exception as e:
            print(f"解码反馈内容时出错: {str(e)}")
            print(traceback.format_exc())
            submission.feedback = "[反馈内容无法显示]"
        
        assignment = Assignment.query.get_or_404(submission.assignment_id)
        knowledge_audience = (
            'admin'
            if current_user.usertype == '管理员'
            else 'teacher'
            if current_user.usertype == '教师'
            else 'student'
        )
        knowledge_evidence = _assignment_knowledge_evidence(
            assignment.id,
            audience=knowledge_audience,
        )
        review = get_submission_review(submission.id)
        ai_feedback_signal = None
        ai_feedback_view = (
            display_submission_ai_feedback(submission.ai_feedback)
            if submission.ai_feedback else None
        )
        if (
            submission.ai_feedback
            and current_user.student_id == submission.student_id
        ):
            ai_feedback_signal = get_ai_feedback_signal(
                submission.id,
                current_user.student_id,
            )
        compile_message = None
        if submission.sandbox_status == "compile_error":
            compile_message = db.session.query(SubmissionEvent.message).filter_by(
                submission_id=submission.id, event_type="compile",
            ).order_by(SubmissionEvent.id.desc()).limit(1).scalar()
        review_event = SubmissionEvent.query.filter(
            SubmissionEvent.submission_id == submission.id,
            SubmissionEvent.event_type.in_(("ai_pending", "ai_evaluation", "regrade")),
        ).order_by(SubmissionEvent.id.desc()).first()
        return render_template(
            'submission_detail.html',
            compile_message=compile_message,
            ai_review_status=review_event.status if review_event else None,
            submission=submission,
            assignment=assignment,
            review=review,
            can_access_review=can_access_submission_review(submission, current_user),
            ai_feedback_signal=ai_feedback_signal,
            ai_feedback_view=ai_feedback_view,
            knowledge_evidence=knowledge_evidence,
        )
    except Exception:
        current_app.logger.exception(
            '查看提交详情失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        flash('查看提交详情时出错，请稍后重试。', 'danger')
        return redirect(url_for('assignments.student_assignments'))


def _review_error_redirect(submission_id, message, category='warning'):
    flash(message, category)
    return redirect(url_for('assignments.view_submission', submission_id=submission_id))


def _notify_submission_review(submission, actor, event):
    """Notify only the other scoped participants after an event is committed."""

    recipients = review_notification_recipients(submission, actor)
    event_type = event.get('event')
    if event_type == 'request':
        title = '新的提交复核请求'
        message = '学生已申请教师复核，请打开提交详情查看说明。'
    elif event_type == 'message':
        title = '提交复核有新消息'
        message = f"{event.get('actor_role_label', '参与者')}在复核中发来新消息，请打开提交详情查看。"
    elif event_type == 'status':
        title = '提交复核状态更新'
        message = f"提交复核状态已更新为：{event.get('status_label', '处理中')}。"
    else:
        return

    review_id = str(event.get('review_id') or 'unknown')
    event_id = str(event.get('log_id') or 'unknown')
    submission_url = url_for('assignments.view_submission', submission_id=submission.id)
    for recipient in recipients:
        try:
            create_notification(
                recipient,
                kind='submission_review',
                title=title,
                message=message,
                url=submission_url,
                idempotency_key=f'submission-review:{review_id}:{event_id}:{recipient}',
            )
        except Exception:
            db.session.rollback()
            current_app.logger.warning(
                '提交复核通知保存失败 submission_id=%s recipient_id=%s event_id=%s',
                submission.id,
                recipient,
                event_id,
            )


@assignments.route('/submission/<int:submission_id>/review/request', methods=['POST'])
@login_required
def request_submission_review(submission_id):
    """Create the single review thread owned by the submitting student."""

    submission = Submission.query.get_or_404(submission_id)
    try:
        review, created = create_review_request(
            submission,
            current_user.student_id,
            request.form.get('body', ''),
        )
        if created and review:
            _notify_submission_review(submission, current_user, review['events'][-1])
    except ReviewPermissionError:
        abort(403)
    except ReviewValidationError as exc:
        return _review_error_redirect(submission_id, str(exc))
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '创建提交复核失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        return _review_error_redirect(submission_id, '复核申请暂时无法保存，请稍后重试。', 'danger')

    flash('已提交教师复核申请。', 'success')
    return redirect(url_for('assignments.view_submission', submission_id=submission_id))


@assignments.route('/submission/<int:submission_id>/review/message', methods=['POST'])
@login_required
def add_submission_review_message(submission_id):
    """Append a participant message to an existing review thread."""

    submission = Submission.query.get_or_404(submission_id)
    try:
        review, message_event = add_review_message(
            submission,
            current_user,
            request.form.get('body', ''),
        )
        _notify_submission_review(submission, current_user, message_event)
    except ReviewPermissionError:
        abort(403)
    except (ReviewValidationError, ReviewStatusError) as exc:
        return _review_error_redirect(submission_id, str(exc))
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '提交复核消息保存失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        return _review_error_redirect(submission_id, '复核消息暂时无法保存，请稍后重试。', 'danger')

    flash('复核消息已发送。', 'success')
    return redirect(url_for('assignments.view_submission', submission_id=submission_id))


@assignments.route('/teacher/reviews')
@login_required
@teacher_required
def teacher_review_queue():
    """Show the current teacher/admin review queue with class scoping."""

    selected_status = request.args.get('status', '').strip()
    if selected_status not in REVIEW_STATUS_LABELS:
        selected_status = None
    return render_template(
        'teacher_review_queue.html',
        review_queue=list_review_queue(current_user, status=selected_status),
        review_status_labels=REVIEW_STATUS_LABELS,
        review_status_options=REVIEW_STATUS_OPTIONS,
        selected_status=selected_status,
    )


@assignments.route('/submission/<int:submission_id>/review/status', methods=['POST'])
@login_required
def transition_submission_review(submission_id):
    """Apply one allowed teacher/admin transition from the queue."""

    if not (current_user.is_teacher or current_user.is_admin):
        abort(403)
    submission = Submission.query.get_or_404(submission_id)
    queue_status = request.args.get('status', '').strip()
    if queue_status not in REVIEW_STATUS_LABELS:
        queue_status = None
    try:
        review, status_event = transition_review(
            submission,
            current_user,
            request.form.get('status', ''),
            request.form.get('note', ''),
        )
        _notify_submission_review(submission, current_user, status_event)
    except ReviewPermissionError:
        abort(403)
    except (ReviewStatusError, ReviewValidationError) as exc:
        flash(str(exc), 'warning')
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '提交复核状态更新失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        flash('复核状态暂时无法更新，请稍后重试。', 'danger')
    else:
        flash('复核状态已更新。', 'success')

    if queue_status:
        return redirect(url_for('assignments.teacher_review_queue', status=queue_status))
    return redirect(url_for('assignments.teacher_review_queue'))


@assignments.route('/submission/<int:submission_id>/ai-feedback-signal', methods=['POST'])
@login_required
def save_submission_ai_feedback_signal(submission_id):
    """Save a student's bounded signal about the existing AI feedback."""

    submission = Submission.query.get_or_404(submission_id)
    if current_user.student_id != submission.student_id:
        abort(403)
    try:
        save_ai_feedback_signal(
            submission_id,
            current_user.student_id,
            request.form.get('value', ''),
        )
    except ReviewPermissionError:
        abort(403)
    except ReviewValidationError as exc:
        return _review_error_redirect(submission_id, str(exc))
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'AI 反馈信号保存失败 submission_id=%s actor_id=%s',
            submission_id,
            current_user.student_id,
        )
        return _review_error_redirect(submission_id, '反馈信号暂时无法保存，请稍后重试。', 'danger')

    flash('已记录你的反馈，分数不会因此改变。', 'success')
    return redirect(url_for('assignments.view_submission', submission_id=submission_id))


@assignments.route('/all_submissions')
@login_required
@admin_required
def all_submissions():
    """管理员查看所有提交记录"""
    try:
        per_page = 15
        page = request.args.get('page', 1, type=int)
        
        # 获取筛选参数
        student_id = request.args.get('student_id', '')
        assignment_id = request.args.get('assignment_id', '')
        min_score = request.args.get('min_score', type=float)
        max_score = request.args.get('max_score', type=float)
        
        # 构建查询
        query = Submission.query
        
        if student_id:
            query = query.filter(Submission.student_id == student_id)
        if assignment_id:
            query = query.filter(Submission.assignment_id == assignment_id)
        normalized_score = normalized_submission_score_sql(
            Submission.score, Submission.submitted_at,
        )
        if min_score is not None:
            query = query.filter(normalized_score >= min_score)
        if max_score is not None:
            query = query.filter(normalized_score <= max_score)
            
        # 分页获取提交记录，并按提交时间降序排序
        submissions = query.order_by(desc(Submission.submitted_at)).paginate(
            page=page, per_page=per_page, error_out=False
        )
        
        # 获取所有学生和作业，用于筛选下拉框
        students = User.query.filter_by(usertype='学生').all()
        assignments = Assignment.query.all()
        
        # 创建学生ID到用户名的映射字典
        user_dict = {}
        for student in students:
            user_dict[student.student_id] = student.username
        
        return render_template('all_submissions.html', 
                              submissions=submissions,
                              students=students,
                              assignments=assignments,
                              user_dict=user_dict,
                              filters={
                                  'student_id': student_id,
                                  'assignment_id': assignment_id,
                                  'min_score': min_score,
                                  'max_score': max_score
                              })
    except Exception:
        current_app.logger.exception('查看所有提交记录失败')
        flash('查看所有提交记录时出错，请稍后重试。', 'danger')
        return redirect(url_for('main.admin_dashboard'))


@assignments.route('/submission-history/<int:assignment_id>')
@login_required
@student_required
def submission_history(assignment_id):
    """查看特定作业的提交历史"""
    # 获取作业信息
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_access_assignment(assignment, current_user):
        flash('您无权访问此作业', 'danger')
        return redirect(url_for('main.home'))
    
    # 获取当前学生ID
    student_id = current_user.student_id
    if not student_id:
        flash('会话已过期，请重新登录', 'danger')
        return redirect(url_for('auth.login'))
    
    # 获取该作业的所有提交记录，按时间降序排列
    submissions = Submission.query.filter_by(
        student_id=student_id,
        assignment_id=assignment_id
    ).order_by(desc(Submission.submitted_at)).all()
    
    # 获取学生信息
    student = User.query.get(student_id)
    
    # 计算提交统计信息
    total_submissions = len(submissions)
    # 口径与同文件其他平均分（仅统计已评分提交）及官方统计保持一致：
    # 未评分提交不进分子也不进分母，无已评分提交时回退 0；
    # best_score 同时由该纯函数给出，避免全未评分时泄漏 None。
    scores = [
        normalize_submission_score(submission.score, submission.submitted_at)
        for submission in submissions if submission.score is not None
    ]
    average_score = sum(scores) / len(scores) if scores else 0
    best_score = max(scores) if scores else 0
    
    # 按时间分组的提交
    submissions_by_date = {}
    for submission in submissions:
        date_key = submission.submitted_at.strftime('%Y-%m-%d')
        if date_key not in submissions_by_date:
            submissions_by_date[date_key] = []
        submissions_by_date[date_key].append(submission)

    review_summaries = get_review_summaries(
        [submission.id for submission in submissions],
        actor=current_user,
    )
    
    # 渲染模板
    return render_template(
        'submission_history.html',
        assignment=assignment,
        submissions=submissions,
        submissions_by_date=submissions_by_date,
        review_summaries=review_summaries,
        student=student,
        stats={
            'total': total_submissions,
            'average_score': average_score,
            'best_score': best_score
        }
    )
            
@assignments.route('/teacher')
@login_required
@teacher_required
def teacher_assignments():
    """教师查看自己创建的作业列表"""
    # 只获取当前教师创建的作业
    teacher_assignments = Assignment.query.filter_by(creator_id=current_user.student_id).order_by(Assignment.id.desc()).all()
    assignment_ids = [assignment.id for assignment in teacher_assignments]
    assignment_average_scores = {}
    if assignment_ids:
        assignment_average_scores = dict(db.session.query(
            Submission.assignment_id,
            func.avg(normalized_submission_score_sql(
                Submission.score, Submission.submitted_at,
            )),
        ).filter(
            Submission.assignment_id.in_(assignment_ids),
            Submission.score.isnot(None),
        ).group_by(Submission.assignment_id).all())
    
    # 获取教师管理的班级名称列表
    managed_class_objects = accessible_classes(current_user)
    managed_class_names = [cls.name for cls in managed_class_objects]
    
    # 为每个作业添加一个状态，表示是否已布置给教师的班级
    for assignment in teacher_assignments:
        assignment.display_average_score = assignment_average_scores.get(assignment.id) or 0
        assigned_to_my_classes = []
        target_classes = assignment.get_target_class_list()
        for cls_name in target_classes:
            if cls_name in managed_class_names:
                assigned_to_my_classes.append(cls_name)
        assignment.assigned_to_my_classes = assigned_to_my_classes

    preset_states = {
        preset.assignment_id: student_status(preset)
        for preset in AssignmentThinkingPreset.query.filter(
            AssignmentThinkingPreset.assignment_id.in_(assignment_ids),
            AssignmentThinkingPreset.status == 'generating',
        )
    }
    return render_template(
        'teacher_assignments.html',
        preset_states=preset_states,
        assignments=teacher_assignments,
        current_time=datetime.utcnow(),
        managed_classes=managed_class_objects,
    )


@assignments.route('/question-bank/export')
@login_required
@admin_or_teacher_required
def export_question_bank():
    """导出当前用户可管理的题库。"""
    if current_user.is_admin:
        question_bank = Assignment.query.order_by(Assignment.id.asc()).all()
    else:
        question_bank = Assignment.query.filter_by(
            creator_id=current_user.student_id
        ).order_by(Assignment.id.asc()).all()
    assignment_ids = [assignment.id for assignment in question_bank]
    average_scores = dict(db.session.query(
        Submission.assignment_id,
        func.avg(normalized_submission_score_sql(
            Submission.score, Submission.submitted_at,
        )),
    ).filter(
        Submission.assignment_id.in_(assignment_ids),
        Submission.score.isnot(None),
    ).group_by(Submission.assignment_id).all()) if assignment_ids else {}

    headers = [
        '题目ID',
        '题目标题',
        '题目描述',
        '创建时间',
        '截止时间',
        '布置班级',
        '提交次数',
        '平均分（0–100）',
        '创建教师',
    ]
    rows = []
    for assignment in question_bank:
        rows.append([
            assignment.id,
            safe_export_cell(assignment.title or ''),
            safe_export_cell(assignment.description or ''),
            assignment.created_time.strftime('%Y-%m-%d %H:%M') if assignment.created_time else '',
            assignment.due_date.strftime('%Y-%m-%d %H:%M') if assignment.due_date else '',
            safe_export_cell(', '.join(assignment.get_target_class_list())),
            assignment.count or 0,
            round(float(average_scores.get(assignment.id) or 0), 2),
            safe_export_cell(
                assignment.creator.full_name or assignment.creator.username
                if assignment.creator else ''
            ),
        ])

    export_format = (request.args.get('format') or 'xlsx').strip().lower()
    if export_format in {'xlsx', 'excel'}:
        import pandas as pd

        buffer = BytesIO()
        dataframe = pd.DataFrame(rows, columns=headers)
        with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
            dataframe.to_excel(writer, index=False, sheet_name='题库')
        buffer.seek(0)
        return send_file(
            buffer,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='question_bank.xlsx',
        )

    output = StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    response = Response(
        '\ufeff' + output.getvalue(),
        mimetype='text/csv; charset=utf-8',
    )
    response.headers['Content-Disposition'] = 'attachment; filename=question_bank.csv'
    return response


@assignments.route('/teacher/bulk-repair-presets', methods=['POST'])
@login_required
@teacher_required
def bulk_repair_presets():
    """Repair only selected, unusable learning presets owned by this teacher."""
    from utils.async_tasks import add_generate_preset_task, task_manager

    back = url_for('assignments.teacher_assignments')
    selected = {value for value in request.form.getlist('assignment_ids', type=int)
                if 0 < value <= 2147483647}
    if not selected:
        flash('请至少选择一道题目。', 'warning')
        return redirect(back)

    rows = db.session.query(Assignment.id, AssignmentThinkingPreset).outerjoin(
        AssignmentThinkingPreset, AssignmentThinkingPreset.assignment_id == Assignment.id,
    ).filter(
        Assignment.creator_id == current_user.student_id, Assignment.id.in_(selected),
    ).order_by(Assignment.id).all()
    if not rows:
        flash('没有找到您可以修复的作业。', 'warning')
        return redirect(back)

    # The worker checks readiness again before generating. Leave queued rows
    # untouched so queue saturation cannot strand a preset in "generating".
    queued = skipped = failed = 0
    for assignment_id, preset in rows:
        if student_status(preset) in ('ready', 'generating'):
            skipped += 1
            continue
        if task_manager.is_running and add_generate_preset_task(assignment_id):
            queued += 1
        else:
            failed += 1

    message = f'已提交 {queued} 道题的学习数据修复任务，跳过 {skipped} 道数据正常或正在生成的题目。'
    if failed:
        message += f'另有 {failed} 道题未能加入后台队列，请稍后重试。'
    flash(message, 'warning' if failed else 'info')
    return redirect(back)


@assignments.route('/teacher/bulk-due-date', methods=['POST'])
@login_required
@admin_or_teacher_required
def bulk_update_due_date():
    """统一修改选中题目的截止时间。"""
    selected_ids = []
    for raw_id in request.form.getlist('assignment_ids'):
        try:
            assignment_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if assignment_id > 0 and assignment_id not in selected_ids:
            selected_ids.append(assignment_id)

    redirect_endpoint = (
        'assignments.manage_assignments'
        if current_user.is_admin
        else 'assignments.teacher_assignments'
    )
    if not selected_ids:
        flash('请至少选择一道题目。', 'warning')
        return redirect(url_for(redirect_endpoint))

    clear_due_date = request.form.get('clear_due_date') == '1'
    due_date_text = (request.form.get('due_date') or '').strip()
    due_date = None
    if not clear_due_date:
        if not due_date_text:
            flash('请选择统一的截止时间。', 'warning')
            return redirect(url_for(redirect_endpoint))
        try:
            due_date = datetime.strptime(due_date_text, '%Y-%m-%dT%H:%M')
        except ValueError:
            flash('截止时间格式不正确，请重新选择。', 'danger')
            return redirect(url_for(redirect_endpoint))

    query = Assignment.query.filter(Assignment.id.in_(selected_ids))
    if not current_user.is_admin:
        query = query.filter(Assignment.creator_id == current_user.student_id)
    assignments_to_update = query.all()
    if not assignments_to_update:
        flash('没有找到您可以修改的题目。', 'danger')
        return redirect(url_for(redirect_endpoint))

    try:
        for assignment in assignments_to_update:
            assignment.due_date = due_date
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '批量更新作业截止时间失败 actor_id=%s assignment_ids=%s',
            current_user.student_id,
            selected_ids,
        )
        flash('批量修改失败，请稍后重试。', 'danger')
        return redirect(url_for(redirect_endpoint))

    action = (
        '清除了截止时间'
        if clear_due_date
        else f'统一设置截止时间为 {due_date.strftime("%Y-%m-%d %H:%M")}'
    )
    flash(f'已对 {len(assignments_to_update)} 道题目{action}。', 'success')
    return redirect(url_for(redirect_endpoint))


@assignments.route('/teacher/bulk-classes', methods=['POST'])
@login_required
@teacher_required
def bulk_update_classes():
    """统一更新选中作业的班级分配。"""
    selected_ids = []
    for raw_id in request.form.getlist('assignment_ids'):
        try:
            assignment_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if assignment_id > 0 and assignment_id not in selected_ids:
            selected_ids.append(assignment_id)

    redirect_endpoint = (
        'assignments.manage_assignments'
        if current_user.is_admin
        else 'assignments.teacher_assignments'
    )
    if not selected_ids:
        flash('请至少选择一道题目。', 'warning')
        return redirect(url_for(redirect_endpoint))

    managed_class_names = {
        classroom.name.strip()
        for classroom in accessible_classes(current_user)
        if classroom.name and classroom.name.strip()
    }
    selected_class_names = []
    for raw_name in request.form.getlist('class_names'):
        class_name = (raw_name or '').strip()
        if class_name and class_name not in selected_class_names:
            selected_class_names.append(class_name)

    invalid_class_names = set(selected_class_names) - managed_class_names
    if invalid_class_names:
        flash('只能选择您有权限管理的班级。', 'danger')
        return redirect(url_for(redirect_endpoint))

    clear_classes = request.form.get('clear_classes') == '1'
    if not selected_class_names and not clear_classes:
        flash('请至少选择一个班级，或选择清除班级分配。', 'warning')
        return redirect(url_for(redirect_endpoint))

    query = Assignment.query.filter(Assignment.id.in_(selected_ids))
    if not current_user.is_admin:
        query = query.filter(Assignment.creator_id == current_user.student_id)
    assignments_to_update = query.all()
    if not assignments_to_update:
        flash('没有找到您可以修改的题目。', 'danger')
        return redirect(url_for(redirect_endpoint))

    try:
        for assignment in assignments_to_update:
            preserved_class_names = [
                class_name
                for class_name in assignment.get_target_class_list()
                if class_name not in managed_class_names
            ]
            assignment.set_target_classes(
                preserved_class_names
                if clear_classes
                else preserved_class_names + selected_class_names
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            '批量更新作业班级分配失败 actor_id=%s assignment_ids=%s',
            current_user.student_id,
            selected_ids,
        )
        flash('批量设置班级失败，请稍后重试。', 'danger')
        return redirect(url_for(redirect_endpoint))

    action = '清除了班级分配' if clear_classes else (
        f'统一设置为：{"、".join(selected_class_names)}'
    )
    flash(f'已对 {len(assignments_to_update)} 道题目{action}。', 'success')
    return redirect(url_for(redirect_endpoint))


@assignments.route('/assign/<int:assignment_id>', methods=['GET', 'POST'])
@login_required
@teacher_required
def assign_to_classes(assignment_id):
    """为教师的班级指派作业"""
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_manage_assignment(assignment, current_user):
        flash('您无权修改此作业的班级分配。', 'danger')
        return redirect(url_for('assignments.teacher_assignments'))
    managed_classes = accessible_classes(current_user)
    
    if request.method == 'POST':
        # 获取教师从表单中选择的班级
        selected_class_names = request.form.getlist('class_names')
        managed_class_names = {cls.name for cls in managed_classes}
        invalid_class_names = set(selected_class_names) - managed_class_names
        if invalid_class_names:
            flash('只能把作业布置给您管理的班级。', 'danger')
            return redirect(url_for('assignments.assign_to_classes', assignment_id=assignment_id))
        
        # 获取该作业当前已分配的所有班级
        current_target_classes = set(assignment.get_target_class_list())
        
        # 从当前列表中移除该教师管理的所有班级，以便用新的选择替换
        teacher_class_names = managed_class_names
        current_target_classes -= teacher_class_names
        
        # 添加教师本次选择的班级
        new_target_classes = current_target_classes.union(set(selected_class_names))
        
        # 更新作业的目标班级列表
        assignment.set_target_classes(list(new_target_classes))
        
        try:
            db.session.commit()
            flash(f'作业 "{assignment.title}" 的班级分配已更新。', 'success')
        except Exception:
            db.session.rollback()
            current_app.logger.exception('更新作业班级分配失败 assignment_id=%s', assignment_id)
            flash('更新失败，请稍后重试。', 'danger')
            
        return redirect(url_for('assignments.teacher_assignments'))

    # GET请求：准备数据以渲染表单
    assigned_classes = set(assignment.get_target_class_list())
    average_score = db.session.query(func.avg(normalized_submission_score_sql(
        Submission.score, Submission.submitted_at,
    ))).filter(Submission.assignment_id == assignment.id).scalar() or 0
    return render_template('assign_form.html', assignment=assignment, managed_classes=managed_classes, assigned_classes=assigned_classes, average_score=average_score)


@assignments.route('/teacher/add', methods=['GET', 'POST'])
@login_required
@teacher_required
def add_teacher_assignment():
    """教师创建新作业"""
    form = AssignmentForm()
    focus_knowledge_point = (request.args.get('knowledge_point') or '').strip()
    focus_class_id = request.args.get('class_id', type=int)
    managed_class_objects = accessible_classes(current_user)
    focus_class = None
    if focus_class_id is not None:
        focus_class = next(
            (
                classroom
                for classroom in managed_class_objects
                if classroom.id == focus_class_id
            ),
            None,
        )
        if focus_class is None:
            abort(403)
    if len(focus_knowledge_point) > 50:
        abort(400)
    if focus_knowledge_point and focus_knowledge_point not in KnowledgePointScore.KNOWLEDGE_POINTS:
        abort(400)

    if form.validate_on_submit():
        # 检查作业ID是否已存在
        assignment_id = form.assignment_id.data
        existing_assignment = Assignment.query.get(assignment_id)
        
        if existing_assignment:
            flash('该作业ID已存在，请使用其他ID', 'danger')
            return render_template(
                'teacher_add_assignment.html',
                form=form,
                focus_knowledge_point=focus_knowledge_point,
                focus_knowledge_label=KnowledgePointScore.KNOWLEDGE_POINTS.get(focus_knowledge_point),
                focus_class=focus_class,
            )

        new_assignment = Assignment(
            id=form.assignment_id.data,
            title=form.title.data,
            description=form.description.data,
            due_date=form.due_date.data,
            creator_id=current_user.student_id, # Set the creator
            total_score=0,
            average_score=0.0,
            count=0
        )
        if focus_class is not None:
            new_assignment.set_target_classes([focus_class.name])
        if focus_knowledge_point:
            db.session.add(
                AssignmentKnowledgePoint(
                    assignment=new_assignment,
                    knowledge_point=focus_knowledge_point,
                    weight=1.0,
                    difficulty=1.0,
                    auto_detected=False,
                )
            )
        
        try:
            db.session.add(new_assignment)
            db.session.commit()
            
            # 触发异步生成预设任务
            try:
                from utils.async_tasks import add_generate_preset_task
                add_generate_preset_task(new_assignment.id)
            except Exception as e:
                current_app.logger.error(f"触发预设生成任务失败: {e}")
                
            flash('作业创建成功！', 'success')
            redirect_url = (
                url_for(
                    'assignments.assign_to_classes',
                    assignment_id=new_assignment.id,
                )
                if focus_class is not None
                else url_for('assignments.teacher_assignments')
            )
            # AJAX 提交时返回 JSON，普通提交时重定向
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({
                    'success': True,
                    'assignment_id': new_assignment.id,
                    'redirect': redirect_url,
                })
            return redirect(redirect_url)
        except Exception:
            db.session.rollback()
            current_app.logger.exception('教师创建作业失败')
            flash('创建作业失败，请稍后重试。', 'danger')
            
    return render_template(
        'teacher_add_assignment.html',
        form=form,
        focus_knowledge_point=focus_knowledge_point,
        focus_knowledge_label=KnowledgePointScore.KNOWLEDGE_POINTS.get(focus_knowledge_point),
        focus_class=focus_class,
    )


@assignments.route('/teacher/edit/<int:assignment_id>', methods=['GET', 'POST'])
@login_required
@teacher_required
def edit_assignment(assignment_id):
    """编辑作业详情"""
    assignment = Assignment.query.get_or_404(assignment_id)
    
    # 鉴权：只有管理员或该作业的创建者可以修改
    if current_user.usertype != '管理员' and assignment.creator_id != current_user.student_id:
        flash('您没有权限修改此作业', 'danger')
        return redirect(url_for('assignments.teacher_assignments'))
    
    form = AssignmentForm()
    
    if request.method == 'GET':
        form.assignment_id.data = assignment.id
        form.title.data = assignment.title
        form.description.data = assignment.description
        form.due_date.data = assignment.due_date
    
    if form.validate_on_submit():
        assignment.title = form.title.data
        assignment.description = form.description.data
        assignment.due_date = form.due_date.data
        
        try:
            db.session.commit()
            
            # 触发异步生成预设任务，以便更新
            try:
                from utils.async_tasks import add_generate_preset_task
                add_generate_preset_task(assignment.id)
            except Exception as e:
                current_app.logger.error(f"触发预设生成任务失败: {e}")
                
            flash('作业更新成功！', 'success')
            
            # AJAX 提交时返回 JSON，支持测试用例同步保存
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return jsonify({'success': True, 'assignment_id': assignment.id,
                                 'redirect': url_for('assignments.teacher_assignments')})
            return redirect(url_for('assignments.teacher_assignments'))
        except Exception:
            db.session.rollback()
            current_app.logger.exception('教师更新作业失败 assignment_id=%s', assignment_id)
            flash('更新作业失败，请稍后重试。', 'danger')
            
    knowledge_point_sources = AssignmentKnowledgePoint.query.filter_by(
        assignment_id=assignment.id
    ).order_by(AssignmentKnowledgePoint.id.asc()).all()
    knowledge_point_options = sorted(
        KnowledgePointScore.KNOWLEDGE_POINTS.items(),
        key=lambda item: item[1],
    )
    learning_resources = list_assignment_learning_resources(
        assignment.id, include_withdrawn=True,
    )
    return render_template(
        'edit_assignment.html',
        form=form,
        assignment=assignment,
        knowledge_point_sources=knowledge_point_sources,
        knowledge_point_labels=KnowledgePointScore.KNOWLEDGE_POINTS,
        knowledge_point_options=knowledge_point_options,
        learning_resources=learning_resources,
        resource_revisions=list_assignment_resource_revisions(
            assignment.id, [resource.id for resource in learning_resources],
        ),
    )


@assignments.route(
    '/teacher/edit/<int:assignment_id>/learning-resources',
    methods=['POST'],
)
@login_required
@teacher_required
def update_assignment_learning_resources(assignment_id):
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_manage_assignment(assignment, current_user):
        abort(403)

    action = (request.form.get('action') or '').strip()
    raw_resource_id = (request.form.get('resource_id') or '').strip()
    if action not in {'create', 'update', 'withdraw'}:
        abort(400)
    if action == 'create' and raw_resource_id:
        abort(400)
    if action != 'create' and (
        not raw_resource_id.isascii()
        or not raw_resource_id.isdecimal()
        or len(raw_resource_id) > 12
    ):
        abort(400)
    resource_id = int(raw_resource_id) if raw_resource_id else None
    raw_revision = (request.form.get('expected_revision') or '').strip()
    if action != 'create' and (
        not raw_revision.isascii()
        or not raw_revision.isdecimal()
        or len(raw_revision) > 12
    ):
        abort(400)
    expected_revision = int(raw_revision) if raw_revision else None
    try:
        if action == 'withdraw':
            withdraw_assignment_learning_resource(
                assignment, current_user, resource_id,
                expected_revision=expected_revision,
            )
            flash('学习资料已撤回。', 'success')
        else:
            save_assignment_learning_resource(
                assignment,
                current_user,
                title=request.form.get('title'),
                content=request.form.get('content'),
                knowledge_point=request.form.get('knowledge_point'),
                resource_id=resource_id,
                expected_revision=expected_revision,
            )
            flash('学习资料已保存。', 'success')
    except ValueError as error:
        flash(str(error), 'warning')
    return redirect(
        url_for('assignments.edit_assignment', assignment_id=assignment.id)
        + '#assignment-learning-resources'
    )


@assignments.route(
    '/teacher/edit/<int:assignment_id>/knowledge-points',
    methods=['POST'],
)
@login_required
@teacher_required
def update_assignment_knowledge_points(assignment_id):
    """更新作业知识点来源。"""

    assignment = Assignment.query.get_or_404(assignment_id)
    if current_user.usertype != '管理员' and assignment.creator_id != current_user.student_id:
        flash('您没有权限修改此作业', 'danger')
        return redirect(url_for('assignments.teacher_assignments'))

    raw_source_ids = request.form.getlist('remove_knowledge_point_ids')
    if (
        len(set(raw_source_ids)) != len(raw_source_ids)
        or any(
            not value.isascii()
            or not value.isdecimal()
            or len(value) > 12
            for value in raw_source_ids
        )
    ):
        abort(400)

    remove_source_ids = {int(value) for value in raw_source_ids}
    sources = AssignmentKnowledgePoint.query.filter_by(
        assignment_id=assignment.id
    ).all()
    sources_by_id = {source.id: source for source in sources}
    if not remove_source_ids.issubset(sources_by_id):
        abort(400)

    add_knowledge_point = (request.form.get('add_knowledge_point') or '').strip()
    if (
        add_knowledge_point
        and (
            len(add_knowledge_point) > 50
            or add_knowledge_point not in KnowledgePointScore.KNOWLEDGE_POINTS
        )
    ):
        abort(400)
    if not remove_source_ids and not add_knowledge_point:
        flash('请选择要移除或添加的知识点。', 'warning')
        return redirect(
            url_for('assignments.edit_assignment', assignment_id=assignment.id)
        )

    remaining_codes = {
        source.knowledge_point
        for source in sources
        if source.id not in remove_source_ids
    }
    for source_id in remove_source_ids:
        db.session.delete(sources_by_id[source_id])
    if add_knowledge_point and add_knowledge_point not in remaining_codes:
        db.session.add(
            AssignmentKnowledgePoint(
                assignment_id=assignment.id,
                knowledge_point=add_knowledge_point,
                weight=1.0,
                difficulty=1.0,
                auto_detected=False,
            )
        )

    removed_codes = {
        sources_by_id[source_id].knowledge_point
        for source_id in remove_source_ids
    } - remaining_codes - ({add_knowledge_point} if add_knowledge_point else set())
    withdraw_assignment_resources_for_codes(
        assignment, current_user, removed_codes,
    )

    db.session.commit()
    flash('作业知识点来源已更新。', 'success')
    return redirect(
        url_for('assignments.edit_assignment', assignment_id=assignment.id)
    )
