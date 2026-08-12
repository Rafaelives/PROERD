import os
import secrets
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from proerd_data import (
    close_db,
    create_record,
    dashboard_data,
    delete_record,
    get_db,
    get_record,
    init_db,
    update_record,
)
from proerd_map import build_folium_map, map_dashboard_data


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_SPREADSHEET = next(
    BASE_DIR.glob("*proerd.xlsx"),
    BASE_DIR / "Relatório_proerd.xlsx",
)

app = Flask(__name__)
app.config.from_mapping(
    # Defina APP_SECRET_KEY no ambiente para manter as sessões entre reinícios.
    SECRET_KEY=os.getenv("APP_SECRET_KEY") or secrets.token_hex(32),
    AUTH_USERNAME=os.getenv("APP_USERNAME", "admin"),
    AUTH_PASSWORD=os.getenv("APP_PASSWORD", "Cogeic$2026"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("APP_COOKIE_SECURE", "0") == "1",
    DATABASE=os.getenv(
        "PROERD_DATABASE",
        str(BASE_DIR / "instance" / "proerd.db"),
    ),
    DATABASE_URL=os.getenv("DATABASE_URL", ""),
    SOURCE_SPREADSHEET=os.getenv(
        "PROERD_SPREADSHEET",
        str(DEFAULT_SPREADSHEET),
    ),
    SOURCE_SHEET="localiz_instrut",
    RECORDS_PER_PAGE=20,
    CSRF_ENABLED=True,
)


app.teardown_appcontext(close_db)


@app.before_request
def prepare_database():
    if request.endpoint not in {"static", "healthz"}:
        init_db()


@app.template_filter("number_br")
def number_br(value):
    return f"{int(value or 0):,}".replace(",", ".")


def csrf_token():
    token = session.get("_csrf_token")
    if token is None:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


def validate_csrf():
    if not app.config.get("CSRF_ENABLED", True):
        return

    expected_token = session.get("_csrf_token", "")
    submitted_token = request.form.get("csrf_token", "")
    if not expected_token or not submitted_token:
        abort(400, description="Token CSRF ausente.")
    if not secrets.compare_digest(expected_token, submitted_token):
        abort(400, description="Token CSRF inválido.")


def login_required(view):
    @wraps(view)
    def protected_view(*args, **kwargs):
        if session.get("username") is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return protected_view


TEXT_FIELD_LIMITS = {
    "post_grad": ("Posto/graduação", 30),
    "instructor_name": ("Nome do profissional", 160),
    "role": ("Função", 100),
    "municipality": ("Município atendido", 100),
    "crpm": ("CRPM", 30),
    "ais": ("AIS", 30),
}

COUNT_FIELD_LABELS = {
    "schools": "Escolas vinculadas",
    "classes_kids": "Turmas Kids",
    "students_kids": "Alunos Kids",
    "classes_fifth": "Turmas de 5º ano",
    "students_fifth": "Alunos de 5º ano",
    "classes_seventh": "Turmas de 7º ano",
    "students_seventh": "Alunos de 7º ano",
    "classes_high_school": "Turmas do Ensino Médio",
    "students_high_school": "Alunos do Ensino Médio",
}


def record_from_form(form):
    data = {}
    errors = []

    for field, (label, maximum_length) in TEXT_FIELD_LIMITS.items():
        value = " ".join((form.get(field) or "").split())
        if not value:
            errors.append(f"{label} é obrigatório.")
        elif len(value) > maximum_length:
            errors.append(
                f"{label} deve ter no máximo {maximum_length} caracteres."
            )
        data[field] = value

    year_value = (form.get("year") or "").strip()
    try:
        year = int(year_value)
    except ValueError:
        errors.append("Ano deve ser um número inteiro.")
        year = 0
    else:
        if not 2000 <= year <= 2100:
            errors.append("Ano deve estar entre 2000 e 2100.")
    data["year"] = year

    for field, label in COUNT_FIELD_LABELS.items():
        raw_value = (form.get(field) or "0").strip()
        try:
            value = int(raw_value)
        except ValueError:
            errors.append(f"{label} deve ser um número inteiro.")
            value = 0
        if value < 0:
            errors.append(f"{label} não pode ser negativo.")
        elif value > 1_000_000:
            errors.append(f"{label} excede o limite permitido.")
        data[field] = value

    data["total_classes"] = sum(
        data[field]
        for field in (
            "classes_kids",
            "classes_fifth",
            "classes_seventh",
            "classes_high_school",
        )
    )
    data["total_students"] = sum(
        data[field]
        for field in (
            "students_kids",
            "students_fifth",
            "students_seventh",
            "students_high_school",
        )
    )

    if errors:
        raise ValueError(" ".join(errors))
    return data


def empty_record():
    record = {field: "" for field in TEXT_FIELD_LIMITS}
    record["year"] = 2026
    record.update({field: 0 for field in COUNT_FIELD_LABELS})
    record["total_classes"] = 0
    record["total_students"] = 0
    return record


@app.get("/")
def root():
    """Encaminha o visitante para o login ou para a página inicial."""
    endpoint = "index" if session.get("username") is not None else "login"
    return redirect(url_for(endpoint))


@app.get("/healthz")
def healthz():
    """Confirma que o banco esta acessivel, estruturado e possui a carga inicial."""
    database = None
    try:
        database = get_db()
        database.execute("SELECT 1 FROM proerd_records LIMIT 0")
        readiness = database.execute(
            """
            SELECT COUNT(*) AS seed_marker_count
            FROM app_meta
            WHERE key = 'spreadsheet_imported_at'
            """
        ).fetchone()
        is_ready = (
            readiness is not None
            and int(readiness["seed_marker_count"]) == 1
        )
        database.rollback()
    except Exception:
        if database is not None:
            database.rollback()
        return {"status": "unavailable"}, 503

    if not is_ready:
        return {"status": "unavailable"}, 503
    return {"status": "ok"}


@app.get("/index")
@login_required
def index():
    """Exibe o dashboard e os registros editáveis do PROERD."""
    context = dashboard_data(
        request.args,
        per_page=app.config["RECORDS_PER_PAGE"],
    )

    edit_id = request.args.get("edit", type=int)
    if edit_id is not None:
        edit_record = get_record(edit_id)
        if edit_record is None:
            abort(404)
        form_record = dict(edit_record)
        form_mode = "edit"
    else:
        form_record = empty_record()
        form_mode = "create"

    return render_template(
        "index.html",
        username=session["username"],
        form_record=form_record,
        form_mode=form_mode,
        show_form=edit_id is not None or request.args.get("new") == "1",
        **context,
    )


@app.get("/mapa")
@login_required
def map_dashboard():
    """Exibe o mapa territorial e os indicadores escola-instrutor."""
    response = make_response(
        render_template(
            "mapa.html",
            username=session["username"],
            map_url=url_for("map_embed"),
            **map_dashboard_data(),
        )
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/mapa/embed")
@login_required
def map_embed():
    """Entrega o documento Folium usado pelo iframe autenticado."""
    response = make_response(build_folium_map())
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Content-Security-Policy"] = (
        "sandbox allow-scripts allow-popups"
    )
    return response


@app.route("/login", methods=["GET", "POST"])
def login():
    """Autentica o usuário e inicia uma sessão."""
    if request.method == "GET":
        if session.get("username") is not None:
            return redirect(url_for("index"))
        return render_template("login.html")

    validate_csrf()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""

    if not username or not password:
        return render_template(
            "login.html",
            error="Preencha o usuário e a senha.",
            username=username,
        ), 400

    username_is_valid = secrets.compare_digest(
        username.encode("utf-8"),
        str(app.config["AUTH_USERNAME"]).encode("utf-8"),
    )
    password_is_valid = secrets.compare_digest(
        password.encode("utf-8"),
        str(app.config["AUTH_PASSWORD"]).encode("utf-8"),
    )

    if not (username_is_valid and password_is_valid):
        return render_template(
            "login.html",
            error="Usuário ou senha inválidos.",
            username=username,
        ), 401

    session.clear()
    session["username"] = username
    return redirect(url_for("index"))


@app.post("/records")
@login_required
def create_proerd_record():
    validate_csrf()
    try:
        data = record_from_form(request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("index", new=1))

    record_id = create_record(data)
    flash(f"Registro #{record_id} criado com sucesso.", "success")
    return redirect(url_for("index"))


@app.post("/records/<int:record_id>/update")
@login_required
def update_proerd_record(record_id):
    validate_csrf()
    if get_record(record_id) is None:
        abort(404)

    try:
        data = record_from_form(request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("index", edit=record_id))

    update_record(record_id, data)
    flash(f"Registro #{record_id} atualizado com sucesso.", "success")
    return redirect(url_for("index"))


@app.post("/records/<int:record_id>/delete")
@login_required
def delete_proerd_record(record_id):
    validate_csrf()
    if delete_record(record_id) == 0:
        abort(404)
    flash(f"Registro #{record_id} excluído.", "success")
    return redirect(url_for("index"))


@app.post("/logout")
@login_required
def logout():
    """Encerra a sessão atual."""
    validate_csrf()
    session.clear()
    flash("Sessão encerrada.", "success")
    return redirect(url_for("login"))


if __name__ == "__main__":
    debug_enabled = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug_enabled)
