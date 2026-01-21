import sqlite3
from dataclasses import dataclass
from datetime import date
import streamlit as st

DB_PATH = "padel.db"

# Tarifas €/h (abonado)
RATES = {
    (True, True): 7.5,    # bono + luz
    (True, False): 4.5,   # bono sin luz
    (False, True): 9.0,   # sin bono + luz
    (False, False): 6.0,  # sin bono sin luz
}

def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def init_db(conn: sqlite3.Connection):
    conn.executescript("""
    PRAGMA foreign_keys = ON;

    CREATE TABLE IF NOT EXISTS players (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT NOT NULL UNIQUE
    );

    CREATE TABLE IF NOT EXISTS matches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  played_on TEXT NOT NULL,
  hours REAL NOT NULL,
  use_bono INTEGER NOT NULL,
  with_light INTEGER NOT NULL,
  rate_eur_per_hour REAL NOT NULL,
  total_cost_eur REAL NOT NULL,
  note TEXT,

  team1_p1 INTEGER NOT NULL,
  team1_p2 INTEGER NOT NULL,
  team2_p1 INTEGER NOT NULL,
  team2_p2 INTEGER NOT NULL,

  s1_a INTEGER NOT NULL,
  s1_b INTEGER NOT NULL,
  s2_a INTEGER NOT NULL,
  s2_b INTEGER NOT NULL,
  s3_a INTEGER,
  s3_b INTEGER,
  s3_kind TEXT,

  FOREIGN KEY(team1_p1) REFERENCES players(id),
  FOREIGN KEY(team1_p2) REFERENCES players(id),
  FOREIGN KEY(team2_p1) REFERENCES players(id),
  FOREIGN KEY(team2_p2) REFERENCES players(id)
);

    CREATE TABLE IF NOT EXISTS ledger (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      happened_on TEXT NOT NULL,
      player_id INTEGER NOT NULL,
      kind TEXT NOT NULL, -- MATCH|PAYMENT|TOPUP|ADJUST
      amount_eur REAL NOT NULL,
      note TEXT,
      match_id INTEGER,
      FOREIGN KEY(player_id) REFERENCES players(id),
      FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
    );
    """)

def q(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()

def q1(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()

def ensure_player(conn, name: str) -> int:
    name = name.strip()
    row = q1(conn, "SELECT id FROM players WHERE name=?", (name,))
    if row:
        return int(row["id"])
    cur = conn.execute("INSERT INTO players(name) VALUES(?)", (name,))
    conn.commit()
    return int(cur.lastrowid)

def list_players(conn):
    return q(conn, "SELECT id, name FROM players ORDER BY name")

def balances(conn):
    return q(conn, """
      SELECT p.id, p.name, COALESCE(SUM(l.amount_eur), 0.0) AS balance
      FROM players p
      LEFT JOIN ledger l ON l.player_id = p.id
      GROUP BY p.id, p.name
      ORDER BY balance ASC, p.name ASC
    """)

def player_ledger(conn, pid: int):
    return q(conn, """
      SELECT happened_on, kind, amount_eur, note, match_id
      FROM ledger
      WHERE player_id=?
      ORDER BY happened_on DESC, id DESC
    """, (pid,))

def delete_ledger_entry(conn, ledger_id: int):
    row = q1(conn, "SELECT kind, match_id FROM ledger WHERE id=?", (ledger_id,))
    if not row:
        return

    # No borres cargos de partidos desde aquí
    if row["kind"] == "MATCH" or row["match_id"] is not None:
        raise ValueError("Este movimiento pertenece a un partido. Edita/borra el partido desde 'Editar / eliminar partido'.")

    conn.execute("DELETE FROM ledger WHERE id=?", (ledger_id,))
    conn.commit()

def delete_player_and_related(conn, player_id: int):
    # 1) Encuentra partidos donde participa
    match_ids = q(conn, """
        SELECT id FROM matches
        WHERE team1_p1=? OR team1_p2=? OR team2_p1=? OR team2_p2=?
    """, (player_id, player_id, player_id, player_id))
    match_ids = [int(r["id"]) for r in match_ids]

    # 2) Borra ledger asociado a esos partidos (por si el FK no está en CASCADE en tu DB actual)
    if match_ids:
        placeholders = ",".join(["?"] * len(match_ids))
        conn.execute(f"DELETE FROM ledger WHERE match_id IN ({placeholders})", match_ids)

        # 3) Borra los partidos
        conn.execute(f"DELETE FROM matches WHERE id IN ({placeholders})", match_ids)

    # 4) Borra movimientos manuales del jugador (PAYMENT/TOPUP/ADJUST, etc.)
    conn.execute("DELETE FROM ledger WHERE player_id=?", (player_id,))

    # 5) Borra el jugador
    conn.execute("DELETE FROM players WHERE id=?", (player_id,))
    conn.commit()

def _is_valid_normal_set(a: int, b: int) -> bool:
    hi, lo = (a, b) if a >= b else (b, a)
    # 6-0..6-4
    if hi == 6 and 0 <= lo <= 4:
        return True
    # 7-5 o 7-6
    if hi == 7 and lo in (5, 6):
        return True
    return False

def _is_valid_super_set(a: int, b: int) -> bool:
    hi, lo = (a, b) if a >= b else (b, a)
    return hi >= 10 and (hi - lo) >= 2

def _calc_sets_winner(s1a, s1b, s2a, s2b, s3a, s3b, s3_kind):
    sets_a = 0
    sets_b = 0

    def win(a, b):
        return 1 if a > b else 0

    # Set 1
    if not _is_valid_normal_set(s1a, s1b):
        raise ValueError("Set 1 inválido (ej: 6-3, 7-5, 7-6).")
    sets_a += win(s1a, s1b)
    sets_b += win(s1b, s1a)

    # Set 2
    if not _is_valid_normal_set(s2a, s2b):
        raise ValueError("Set 2 inválido (ej: 6-3, 7-5, 7-6).")
    sets_a += win(s2a, s2b)
    sets_b += win(s2b, s2a)

    # Si ya hay ganador 2-0, no debería haber set 3
    if sets_a == 2 or sets_b == 2:
        if s3a is not None or s3b is not None:
            raise ValueError("Si el partido acabó 2-0, no metas Set 3.")
        return sets_a, sets_b

    # Entonces tiene que existir Set 3
    if s3a is None or s3b is None:
        raise ValueError("Falta Set 3 (el partido va 1-1).")

    if s3_kind == "SUPER":
        if not _is_valid_super_set(s3a, s3b):
            raise ValueError("Super tie-break inválido (ej: 10-8, 11-9).")
    else:
        if not _is_valid_normal_set(s3a, s3b):
            raise ValueError("Set 3 inválido (ej: 6-4, 7-6) o marca SUPER si fue 10-8.")

    sets_a += win(s3a, s3b)
    sets_b += win(s3b, s3a)

    # Confirmar ganador a 2 sets
    if not (sets_a == 2 or sets_b == 2):
        raise ValueError("Marcador inválido: el ganador debe llegar a 2 sets.")

    return sets_a, sets_b

def _count_sets_and_games(m):
    """
    Devuelve:
      sets_a, sets_b,
      games_a, games_b   (con SUPER como 1-0)
    """
    sets_a = sets_b = 0
    games_a = games_b = 0

    def win(a, b):
        return 1 if a > b else 0

    # Set 1
    sets_a += win(m["s1_a"], m["s1_b"])
    sets_b += win(m["s1_b"], m["s1_a"])
    games_a += m["s1_a"]
    games_b += m["s1_b"]

    # Set 2
    sets_a += win(m["s2_a"], m["s2_b"])
    sets_b += win(m["s2_b"], m["s2_a"])
    games_a += m["s2_a"]
    games_b += m["s2_b"]

    # Set 3 (si existe)
    if m["s3_a"] is not None and m["s3_b"] is not None:
        sets_a += win(m["s3_a"], m["s3_b"])
        sets_b += win(m["s3_b"], m["s3_a"])

        if (m["s3_kind"] or "NORMAL") == "SUPER":
            # super tie-break cuenta como 1-0
            if m["s3_a"] > m["s3_b"]:
                games_a += 1
            else:
                games_b += 1
        else:
            games_a += m["s3_a"]
            games_b += m["s3_b"]

    return sets_a, sets_b, games_a, games_b

def format_score(m) -> str:
    s = f'{m["s1_a"]}-{m["s1_b"]} {m["s2_a"]}-{m["s2_b"]}'
    if m["s3_a"] is not None and m["s3_b"] is not None:
        tag = " (SUPER)" if (m["s3_kind"] or "NORMAL") == "SUPER" else ""
        s += f' {m["s3_a"]}-{m["s3_b"]}{tag}'
    return s

def format_sets_result(m) -> str:
    sets_a, sets_b, _, _ = _count_sets_and_games(m)
    return f"{sets_a}-{sets_b}"


def add_match(conn, played_on: str, hours: float, use_bono: bool, with_light: bool,
              t1p1: int, t1p2: int, t2p1: int, t2p2: int,
              s1a: int, s1b: int, s2a: int, s2b: int,
              s3a: int | None, s3b: int | None, s3_kind: str | None,
              note: str):
    # Validaciones mínimas
    players = [t1p1, t1p2, t2p1, t2p2]
    if len(set(players)) != 4:
        raise ValueError("Tienen que ser 4 jugadores distintos.")
    if hours <= 0:
        raise ValueError("Horas debe ser > 0.")

    # Normalizar tipo set 3
    s3_kind = (s3_kind or "NORMAL").upper()
    if s3_kind not in ("NORMAL", "SUPER"):
        raise ValueError("Set 3: tipo inválido.")

    # Validar marcador y deducir ganador por sets
    _calc_sets_winner(s1a, s1b, s2a, s2b, s3a, s3b, s3_kind)

    rate = RATES[(use_bono, with_light)]
    total = rate * hours
    share = total / 4.0

    cur = conn.execute("""
      INSERT INTO matches(
        played_on, hours, use_bono, with_light, rate_eur_per_hour, total_cost_eur, note,
        team1_p1, team1_p2, team2_p1, team2_p2,
        s1_a, s1_b, s2_a, s2_b, s3_a, s3_b, s3_kind
      ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        played_on, hours, int(use_bono), int(with_light), rate, total, note.strip() or None,
        t1p1, t1p2, t2p1, t2p2,
        int(s1a), int(s1b), int(s2a), int(s2b),
        (int(s3a) if s3a is not None else None),
        (int(s3b) if s3b is not None else None),
        (s3_kind if (s3a is not None and s3b is not None) else None)
    ))
    match_id = int(cur.lastrowid)

    # Ledger: cargo a cada jugador
    for pid in players:
        conn.execute("""
          INSERT INTO ledger(happened_on, player_id, kind, amount_eur, note, match_id)
          VALUES(?, ?, 'MATCH', ?, ?, ?)
        """, (played_on, pid, -share, "Partido", match_id))

    conn.commit()
    return match_id, total, share


def add_payment(conn, happened_on: str, player_id: int, amount: float, note: str, kind: str):
    if amount <= 0:
        raise ValueError("El importe debe ser > 0.")
    conn.execute("""
      INSERT INTO ledger(happened_on, player_id, kind, amount_eur, note)
      VALUES(?, ?, ?, ?, ?)
    """, (happened_on, player_id, kind, float(amount), note.strip() or None))
    conn.commit()

def matches_table(conn, limit=200):
    return q(conn, f"""
      SELECT m.*,
        p1.name AS t1p1_name, p2.name AS t1p2_name, p3.name AS t2p1_name, p4.name AS t2p2_name
      FROM matches m
      JOIN players p1 ON p1.id=m.team1_p1
      JOIN players p2 ON p2.id=m.team1_p2
      JOIN players p3 ON p3.id=m.team2_p1
      JOIN players p4 ON p4.id=m.team2_p2
      ORDER BY m.played_on DESC, m.id DESC
      LIMIT {int(limit)}
    """)

def delete_match(conn, match_id: int):
    # borra el partido y sus entradas de ledger asociadas
    conn.execute("DELETE FROM ledger WHERE match_id=?", (match_id,))
    conn.execute("DELETE FROM matches WHERE id=?", (match_id,))
    conn.commit()

def update_match(conn, match_id: int, played_on: str, hours: float, use_bono: bool, with_light: bool,
                 t1p1: int, t1p2: int, t2p1: int, t2p2: int,
                 s1a: int, s1b: int, s2a: int, s2b: int,
                 s3a: int | None, s3b: int | None, s3_kind: str | None,
                 note: str):
    players = [t1p1, t1p2, t2p1, t2p2]
    if len(set(players)) != 4:
        raise ValueError("Tienen que ser 4 jugadores distintos.")
    if hours <= 0:
        raise ValueError("Horas debe ser > 0.")

    s3_kind = (s3_kind or "NORMAL").upper()
    if s3_kind not in ("NORMAL", "SUPER"):
        raise ValueError("Set 3: tipo inválido.")

    # Validar marcador (y que haya ganador a 2 sets)
    _calc_sets_winner(s1a, s1b, s2a, s2b, s3a, s3b, s3_kind)

    rate = RATES[(use_bono, with_light)]
    total = rate * hours
    share = total / 4.0

    conn.execute("""
      UPDATE matches
      SET played_on=?, hours=?, use_bono=?, with_light=?, rate_eur_per_hour=?, total_cost_eur=?, note=?,
          team1_p1=?, team1_p2=?, team2_p1=?, team2_p2=?,
          s1_a=?, s1_b=?, s2_a=?, s2_b=?, s3_a=?, s3_b=?, s3_kind=?
      WHERE id=?
    """, (
        played_on, hours, int(use_bono), int(with_light), rate, total, note.strip() or None,
        t1p1, t1p2, t2p1, t2p2,
        int(s1a), int(s1b), int(s2a), int(s2b),
        (int(s3a) if s3a is not None else None),
        (int(s3b) if s3b is not None else None),
        (s3_kind if (s3a is not None and s3b is not None) else None),
        match_id
    ))

    # Recalcula ledger del partido: borra y recrea los 4 cargos
    conn.execute("DELETE FROM ledger WHERE match_id=?", (match_id,))
    for pid in players:
        conn.execute("""
          INSERT INTO ledger(happened_on, player_id, kind, amount_eur, note, match_id)
          VALUES(?, ?, 'MATCH', ?, ?, ?)
        """, (played_on, pid, -share, "Partido (editado)", match_id))

    conn.commit()


def compute_ranking(conn):
    players = list_players(conn)
    stats = {
        int(p["id"]): {
            "name": p["name"],
            "points": 0,
            "wins": 0,
            "sets_diff": 0,
            "games_diff": 0,
            "played": 0,
        }
        for p in players
    }

    ms = q(conn, "SELECT * FROM matches")

    for m in ms:
        sets_a, sets_b, games_a, games_b = _count_sets_and_games(m)

        # Determinar ganador
        if sets_a > sets_b:
            winner = "A"
        else:
            winner = "B"

        # Puntos
        if abs(sets_a - sets_b) == 2:  # 2-0
            pts_w = 3
            pts_l = 0
        else:  # 2-1
            pts_w = 2
            pts_l = 1

        teamA = [m["team1_p1"], m["team1_p2"]]
        teamB = [m["team2_p1"], m["team2_p2"]]

        for pid in teamA + teamB:
            stats[pid]["played"] += 1

        if winner == "A":
            for pid in teamA:
                stats[pid]["points"] += pts_w
                stats[pid]["wins"] += 1
                stats[pid]["sets_diff"] += (sets_a - sets_b)
                stats[pid]["games_diff"] += (games_a - games_b)
            for pid in teamB:
                stats[pid]["points"] += pts_l
                stats[pid]["sets_diff"] += (sets_b - sets_a)
                stats[pid]["games_diff"] += (games_b - games_a)
        else:
            for pid in teamB:
                stats[pid]["points"] += pts_w
                stats[pid]["wins"] += 1
                stats[pid]["sets_diff"] += (sets_b - sets_a)
                stats[pid]["games_diff"] += (games_b - games_a)
            for pid in teamA:
                stats[pid]["points"] += pts_l
                stats[pid]["sets_diff"] += (sets_a - sets_b)
                stats[pid]["games_diff"] += (games_a - games_b)

    # Orden final
    ranking = list(stats.values())
    ranking.sort(
        key=lambda r: (
            -r["points"],
            -r["wins"],
            -r["sets_diff"],
            -r["games_diff"],
        )
    )

    return ranking



# ---------------- UI ----------------

st.set_page_config(page_title="Padelchaos", layout="wide")

st.markdown("""
<style>
/* ancho y aire */
.block-container { padding-top: 1.2rem; padding-bottom: 2rem; }

/* títulos más compactos */
h1, h2, h3 { letter-spacing: -0.02em; }

/* tarjetas */
.pcard {
  background: rgba(255,255,255,0.04);
  border: 1px solid rgba(255,255,255,0.08);
  border-radius: 16px;
  padding: 14px 16px;
  margin: 8px 0;
}
.prow { display:flex; justify-content:space-between; align-items:center; gap:12px; }
.pname { font-weight: 700; font-size: 1.02rem; }
.psub { opacity: 0.75; font-size: 0.86rem; margin-top: 2px; }
.pval { font-weight: 800; font-size: 1.15rem; }
.badge {
  font-size: 0.78rem; padding: 3px 9px; border-radius: 999px;
  border: 1px solid rgba(255,255,255,0.15); opacity: 0.9;
}
.badge.red { background: rgba(239,68,68,0.12); border-color: rgba(239,68,68,0.25); }
.badge.green { background: rgba(34,197,94,0.12); border-color: rgba(34,197,94,0.25); }
.badge.gray { background: rgba(148,163,184,0.12); border-color: rgba(148,163,184,0.25); }

/* quita un poco el look “contable” de los dataframes */
[data-testid="stDataFrame"] { border-radius: 14px; overflow:hidden; }
</style>
""", unsafe_allow_html=True)


conn = get_conn()
init_db(conn)

st.title("🥎 Padelchaos")

# Sidebar: modo admin
admin_key = st.sidebar.text_input("modo admin", type="password")
is_admin = False

try:
    expected = st.secrets["ADMIN_KEY"]
except Exception:
    expected = ""

if expected and admin_key:
    is_admin = (admin_key == expected)

# Tabs principales
tab_dash, tab_matches, tab_ranking, tab_admin = st.tabs(["Dashboard", "Partidos", "Ranking", "Admin"])

with tab_dash:
    bals = balances(conn)

    # ---- KPIs arriba ----
    total_neg = sum(abs(float(r["balance"])) for r in bals if float(r["balance"]) < 0)
    total_pos = sum(float(r["balance"]) for r in bals if float(r["balance"]) > 0)
    total_matches = int(q1(conn, "SELECT COUNT(*) AS n FROM matches")["n"])
    month_matches = int(q1(conn, "SELECT COUNT(*) AS n FROM matches WHERE substr(played_on,1,7)=substr(date('now'),1,7)")["n"])

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Deuda total", f"{total_neg:.2f} €")
    k2.metric("Crédito total", f"{total_pos:.2f} €")
    k3.metric("Partidos totales", f"{total_matches}")
    k4.metric("Partidos este mes", f"{month_matches}")

    cols = st.columns([1.2, 1.8])

    # ---- Columna izquierda: tarjetas de saldos + detalle ----
    with cols[0]:
        if not bals:
            st.info("Aún no hay jugadores. Entra en Admin y crea jugadores.")
        else:
            st.subheader("Saldos")

            if not bals:
                st.info("Aún no hay jugadores. Entra en Admin y crea jugadores.")
            else:
                for i, r in enumerate(bals):
                    b = float(r["balance"])
                    if b < 0:
                        badge_txt, badge_cls = "Debe", "red"
                    elif b > 0:
                        badge_txt, badge_cls = "A favor", "green"
                    else:
                        badge_txt, badge_cls = "OK", "gray"

                    left, right = st.columns([3, 1])
                    with left:
                        st.markdown(
                            f'<div class="pname">{r["name"]} <span class="badge {badge_cls}">{badge_txt}</span></div>'
                            f'<div class="psub">Saldo</div>',
                            unsafe_allow_html=True
                        )
                    with right:
                        st.markdown(f'<div class="pval" style="text-align:right">{b:.2f} €</div>',
                                    unsafe_allow_html=True)

                    if i != len(bals) - 1:
                        st.markdown('<div style="height:10px"></div>', unsafe_allow_html=True)
                        st.markdown('<hr style="border:none;border-top:1px solid rgba(255,255,255,0.08);margin:0">',
                                    unsafe_allow_html=True)
                        st.markdown('<div style="height:10px"></div>', unsafe_allow_html=True)

            st.markdown("### Detalle jugador")

            names = [r["name"] for r in bals]
            selected = st.selectbox("Jugador", names, key="player_select")
            row = q1(conn, "SELECT id FROM players WHERE name=?", (selected,))
            if not row:
                st.error("No encuentro ese jugador en la base de datos.")
            else:
                pid = int(row["id"])

                months = q(conn, "SELECT DISTINCT substr(happened_on,1,7) AS ym FROM ledger ORDER BY ym DESC")
                month_opts = ["(todos)"] + [m["ym"] for m in months if m["ym"]]
                sel_month = st.selectbox("Mes", month_opts, key="ledger_month")

                if sel_month == "(todos)":
                    led = player_ledger(conn, pid)
                    spent_row = q1(conn, "SELECT COALESCE(SUM(CASE WHEN amount_eur<0 THEN -amount_eur ELSE 0 END),0) AS spent FROM ledger WHERE player_id=?", (pid,))
                    paid_row  = q1(conn, "SELECT COALESCE(SUM(CASE WHEN amount_eur>0 THEN amount_eur ELSE 0 END),0) AS paid  FROM ledger WHERE player_id=?", (pid,))
                else:
                    led = q(conn, """
                        SELECT happened_on, kind, amount_eur, note, match_id
                        FROM ledger
                        WHERE player_id=? AND substr(happened_on,1,7)=?
                        ORDER BY happened_on DESC, id DESC
                    """, (pid, sel_month))
                    spent_row = q1(conn, """
                        SELECT COALESCE(SUM(CASE WHEN amount_eur<0 THEN -amount_eur ELSE 0 END),0) AS spent
                        FROM ledger WHERE player_id=? AND substr(happened_on,1,7)=?
                    """, (pid, sel_month))
                    paid_row = q1(conn, """
                        SELECT COALESCE(SUM(CASE WHEN amount_eur>0 THEN amount_eur ELSE 0 END),0) AS paid
                        FROM ledger WHERE player_id=? AND substr(happened_on,1,7)=?
                    """, (pid, sel_month))

                spent = float(spent_row["spent"])
                paid = float(paid_row["paid"])
                s1, s2 = st.columns(2)
                s1.metric("Gasto (cargos)", f"{spent:.2f} €")
                s2.metric("Pagos/recargas", f"{paid:.2f} €")

                led_data = [
                    {"Fecha": x["happened_on"], "Tipo": x["kind"], "Importe (€)": round(float(x["amount_eur"]), 2), "Nota": x["note"] or ""}
                    for x in led
                ]
                st.dataframe(led_data, width="stretch", hide_index=True)

    # ---- Columna derecha: feed de partidos ----
    with cols[1]:
        st.subheader("Últimos partidos")

        ms = matches_table(conn, limit=20)
        if not ms:
            st.info("Aún no hay partidos.")
        else:
            for m in ms:
                marcador = format_score(m)
                res = format_sets_result(m)

                e1 = f'{m["t1p1_name"]} / {m["t1p2_name"]}'
                e2 = f'{m["t2p1_name"]} / {m["t2p2_name"]}'
                meta = f'{float(m["hours"]):g}h · {"bono" if m["use_bono"] else "sin bono"} · {"luz" if m["with_light"] else "sin luz"} · {float(m["total_cost_eur"]):.2f}€'

                st.markdown(f"""
                <div class="pcard">
                  <div class="prow">
                    <div>
                      <div class="pname">{m["played_on"]} · {res}</div>
                      <div class="psub">{marcador}</div>
                      <div class="psub">{e1} <b>vs</b> {e2}</div>
                      <div class="psub">{meta}</div>
                    </div>
                  </div>
                </div>
                """, unsafe_allow_html=True)

with tab_matches:
    st.subheader("Historial de partidos")
    ms = matches_table(conn, limit=200)
    rows = []
    for m in ms:
        rows.append({
            "Fecha": m["played_on"],
            "Equipo 1": f'{m["t1p1_name"]} / {m["t1p2_name"]}',
            "Equipo 2": f'{m["t2p1_name"]} / {m["t2p2_name"]}',
            "Resultado": format_sets_result(m),
            "Sets": format_score(m),
            "Horas": m["hours"],
            "Tarifa €/h": m["rate_eur_per_hour"],
            "Coste total": round(float(m["total_cost_eur"]), 2),
            "Nota": m["note"] or "",
        })

    st.dataframe(rows, width="stretch", hide_index=True)

with tab_ranking:
    st.subheader("Ranking (Victorias + desempate por diferencia de juegos)")
    rk = compute_ranking(conn)
    st.dataframe(rk, width="stretch", hide_index=True)

with tab_admin:
    if not is_admin:
        st.info("Introduce la clave en la barra lateral para habilitar el modo admin.")
    else:
        st.subheader("Admin · Alta rápida de jugadores")
        c1, c2 = st.columns([1, 1])
        with c1:
            new_name = st.text_input("Nombre jugador (ej. Sergio)")
            if st.button("Crear/asegurar jugador"):
                if not new_name.strip():
                    st.error("Nombre vacío.")
                else:
                    pid = ensure_player(conn, new_name)
                    st.success(f"OK. Jugador listo: {new_name} (id={pid})")

        st.divider()
        st.subheader("Admin · Añadir partido (4 jugadores)")
        players = list_players(conn)
        if len(players) < 4:
            st.warning("Crea al menos 4 jugadores para poder añadir partidos.")
        else:
            name_by_id = {int(p["id"]): p["name"] for p in players}
            ids = [int(p["id"]) for p in players]

            a1, a2, a3 = st.columns(3)
            with a1:
                played_on = st.date_input("Fecha", value=date.today()).isoformat()
                hours = st.number_input("Horas", min_value=0.25, step=0.25, value=2.0)
            with a2:
                use_bono = st.selectbox("¿Bono?", [True, False], format_func=lambda x: "Sí" if x else "No")
                with_light = st.selectbox("¿Luz?", [True, False], format_func=lambda x: "Sí" if x else "No")

            st.markdown("**Marcador por sets (Equipo 1 = A, Equipo 2 = B)**")

            s1c1, s1c2, s1c3 = st.columns([1, 1, 1])
            with s1c1:
                s1a = st.number_input("Set 1 · A", min_value=0, step=1, value=6, key="s1a_add")
            with s1c2:
                s1b = st.number_input("Set 1 · B", min_value=0, step=1, value=3, key="s1b_add")
            with s1c3:
                st.caption("Ej: 6-3, 7-5, 7-6")

            s2c1, s2c2, s2c3 = st.columns([1, 1, 1])
            with s2c1:
                s2a = st.number_input("Set 2 · A", min_value=0, step=1, value=6, key="s2a_add")
            with s2c2:
                s2b = st.number_input("Set 2 · B", min_value=0, step=1, value=4, key="s2b_add")
            with s2c3:
                st.caption("Si queda 1-1, habrá Set 3")

            s3_kind = st.selectbox("Set 3 · Tipo", ["NORMAL", "SUPER"], key="s3kind_add")

            s3c1, s3c2 = st.columns(2)
            with s3c1:
                s3a_raw = st.text_input("Set 3 · A (vacío si 2-0)", value="", key="s3a_add_txt")
            with s3c2:
                s3b_raw = st.text_input("Set 3 · B (vacío si 2-0)", value="", key="s3b_add_txt")


            def _to_int_or_none(x: str):
                x = (x or "").strip()
                if x == "":
                    return None
                return int(x)


            try:
                s3a = _to_int_or_none(s3a_raw)
                s3b = _to_int_or_none(s3b_raw)
            except Exception:
                st.error("Set 3: usa números (ej: 6 y 4, o 10 y 8) o déjalo vacío si fue 2-0.")
                s3a, s3b = None, None

            b1, b2 = st.columns(2)
            with b1:
                st.markdown("**Equipo 1**")
                t1p1 = st.selectbox("Jugador 1", ids, format_func=lambda i: name_by_id[i], key="t1p1")
                t1p2 = st.selectbox("Jugador 2", ids, format_func=lambda i: name_by_id[i], key="t1p2")
            with b2:
                st.markdown("**Equipo 2**")
                t2p1 = st.selectbox("Jugador 3", ids, format_func=lambda i: name_by_id[i], key="t2p1")
                t2p2 = st.selectbox("Jugador 4", ids, format_func=lambda i: name_by_id[i], key="t2p2")

            note = st.text_input("Nota (opcional)", "")

            rate = RATES[(use_bono, with_light)]
            total = rate * float(hours)
            share = total / 4.0
            st.caption(f"Tarifa: {rate} €/h · Coste total: {total:.2f} € · Por jugador: {share:.2f} €")

            if st.button("Guardar partido"):
                try:
                    mid, total2, share2 = add_match(
                        conn, played_on, float(hours), bool(use_bono), bool(with_light),
                        int(t1p1), int(t1p2), int(t2p1), int(t2p2),
                        int(s1a), int(s1b), int(s2a), int(s2b),
                        s3a, s3b, s3_kind,
                        note
                    )

                    st.success(f"OK. Partido guardado (id={mid}). Coste {total2:.2f}€ / {share2:.2f}€ por jugador.")
                except Exception as e:
                    st.error(str(e))

        st.divider()
        st.subheader("Admin · Editar / eliminar partido")

        ms = matches_table(conn, limit=200)
        if not ms:
            st.info("No hay partidos todavía.")
        else:
            # selector por texto
            options = []
            m_by_label = {}
            for m in ms:
                def _fmt_sets_short(m):
                    s = f'{m["s1_a"]}-{m["s1_b"]} {m["s2_a"]}-{m["s2_b"]}'
                    if m["s3_a"] is not None and m["s3_b"] is not None:
                        tag = " (SUPER)" if (m["s3_kind"] or "") == "SUPER" else ""
                        s += f' {m["s3_a"]}-{m["s3_b"]}{tag}'
                    return s


                label = f'#{m["id"]} · {m["played_on"]} · {m["t1p1_name"]}/{m["t1p2_name"]} vs {m["t2p1_name"]}/{m["t2p2_name"]} · {_fmt_sets_short(m)}'

                options.append(label)
                m_by_label[label] = m

            sel = st.selectbox("Selecciona partido", options, key="edit_match_sel")
            m = m_by_label[sel]
            mid = int(m["id"])

            # defaults del partido
            players = list_players(conn)
            name_by_id = {int(p["id"]): p["name"] for p in players}
            ids = [int(p["id"]) for p in players]

            e1, e2, e3 = st.columns(3)
            with e1:
                e_date = st.text_input("Fecha", value=m["played_on"], key="edit_date")
                e_hours = st.number_input("Horas", min_value=0.25, step=0.25, value=float(m["hours"]), key="edit_hours")
            with e2:
                e_bono = st.selectbox("¿Bono?", [True, False], index=0 if m["use_bono"] else 1,
                                      format_func=lambda x: "Sí" if x else "No", key="edit_bono")
                e_light = st.selectbox("¿Luz?", [True, False], index=0 if m["with_light"] else 1,
                                       format_func=lambda x: "Sí" if x else "No", key="edit_light")

                st.markdown("**Marcador por sets (Equipo 1 = A, Equipo 2 = B)**")

                es1, es2 = st.columns(2)
                with es1:
                    e_s1a = st.number_input("Set 1 · A", min_value=0, step=1, value=int(m["s1_a"]), key="edit_s1a")
                    e_s2a = st.number_input("Set 2 · A", min_value=0, step=1, value=int(m["s2_a"]), key="edit_s2a")
                with es2:
                    e_s1b = st.number_input("Set 1 · B", min_value=0, step=1, value=int(m["s1_b"]), key="edit_s1b")
                    e_s2b = st.number_input("Set 2 · B", min_value=0, step=1, value=int(m["s2_b"]), key="edit_s2b")

                e_s3_kind = st.selectbox(
                    "Set 3 · Tipo",
                    ["NORMAL", "SUPER"],
                    index=1 if (m["s3_kind"] or "NORMAL") == "SUPER" else 0,
                    key="edit_s3kind"
                )

                # set 3 opcional (texto para permitir vacío)
                e_s3a_txt = st.text_input("Set 3 · A (vacío si 2-0)",
                                          value="" if m["s3_a"] is None else str(int(m["s3_a"])), key="edit_s3a_txt")
                e_s3b_txt = st.text_input("Set 3 · B (vacío si 2-0)",
                                          value="" if m["s3_b"] is None else str(int(m["s3_b"])), key="edit_s3b_txt")


                def _to_int_or_none(x: str):
                    x = (x or "").strip()
                    if x == "":
                        return None
                    return int(x)


                try:
                    e_s3a = _to_int_or_none(e_s3a_txt)
                    e_s3b = _to_int_or_none(e_s3b_txt)
                except Exception:
                    st.error("Set 3: usa números (ej: 6 y 4, o 10 y 8) o déjalo vacío si fue 2-0.")
                    e_s3a, e_s3b = None, None

            f1, f2 = st.columns(2)
            with f1:
                st.markdown("**Equipo 1**")
                e_t1p1 = st.selectbox("Jugador 1", ids, index=ids.index(int(m["team1_p1"])),
                                      format_func=lambda i: name_by_id[i], key="edit_t1p1")
                e_t1p2 = st.selectbox("Jugador 2", ids, index=ids.index(int(m["team1_p2"])),
                                      format_func=lambda i: name_by_id[i], key="edit_t1p2")
            with f2:
                st.markdown("**Equipo 2**")
                e_t2p1 = st.selectbox("Jugador 3", ids, index=ids.index(int(m["team2_p1"])),
                                      format_func=lambda i: name_by_id[i], key="edit_t2p1")
                e_t2p2 = st.selectbox("Jugador 4", ids, index=ids.index(int(m["team2_p2"])),
                                      format_func=lambda i: name_by_id[i], key="edit_t2p2")

            e_note = st.text_input("Nota", value=m["note"] or "", key="edit_note")

            rate = RATES[(bool(e_bono), bool(e_light))]
            total = rate * float(e_hours)
            share = total / 4.0
            st.caption(f"Tarifa: {rate} €/h · Coste total: {total:.2f} € · Por jugador: {share:.2f} €")

            b1, b2 = st.columns([1, 1])
            with b1:
                if st.button("Guardar cambios", key="btn_save_changes"):
                    try:
                        update_match(
                            conn, mid, e_date, float(e_hours), bool(e_bono), bool(e_light),
                            int(e_t1p1), int(e_t1p2), int(e_t2p1), int(e_t2p2),
                            int(e_s1a), int(e_s1b), int(e_s2a), int(e_s2b),
                            e_s3a, e_s3b, e_s3_kind,
                            e_note
                        )

                        st.success("Partido actualizado.")
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))

            with b2:
                st.warning("Borrar elimina también los cargos en saldos de ese partido.")
                if st.button("Eliminar partido", key="btn_delete_match"):
                    delete_match(conn, mid)
                    st.success("Partido eliminado.")
                    st.rerun()

        st.divider()
        st.subheader("Admin · Pagos / recargas (ajustes de saldo)")
        players = list_players(conn)
        if players:
            name_by_id = {int(p["id"]): p["name"] for p in players}
            ids = [int(p["id"]) for p in players]

            c1, c2, c3, c4 = st.columns([1.2, 1.2, 1, 1.4])
            with c1:
                d = st.date_input("Fecha movimiento", value=date.today(), key="mov_date").isoformat()
                pid = st.selectbox("Jugador", ids, format_func=lambda i: name_by_id[i], key="mov_pid")
            with c2:
                kind = st.selectbox("Tipo", ["PAYMENT", "TOPUP", "ADJUST"], format_func=lambda k: {
                    "PAYMENT": "Pago (reduce deuda)",
                    "TOPUP": "Recarga/adelanto (crédito)",
                    "ADJUST": "Ajuste manual"
                }[k])
            with c3:
                amount = st.number_input("Importe (+€)", min_value=0.01, step=0.5, value=10.0, key="mov_amount")
            with c4:
                mov_note = st.text_input("Nota", value="", key="mov_note")

            if st.button("Guardar movimiento", key="btn_save_movement"):
                try:
                    add_payment(conn, d, int(pid), float(amount), mov_note, kind)
                    st.success("OK. Movimiento guardado.")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))

            # --- BLOQUE INDEPENDIENTE: BORRAR MOVIMIENTO ---
            st.divider()
            st.subheader("Admin · Borrar movimiento (pagos/recargas/ajustes)")

            rows = q(conn, """
                           SELECT l.id, l.happened_on, l.kind, l.amount_eur, l.note, p.name
                           FROM ledger l
                                    JOIN players p ON p.id = l.player_id
                           WHERE l.match_id IS NULL
                             AND l.kind IN ('PAYMENT', 'TOPUP', 'ADJUST')
                           ORDER BY l.happened_on DESC, l.id DESC LIMIT 200
                           """)

            if not rows:
                st.info("No hay movimientos manuales para borrar.")
            else:
                options = []
                by_label = {}
                for r in rows:
                    label = (
                        f'#{r["id"]} · {r["happened_on"]} · {r["name"]} · {r["kind"]} · '
                        f'{float(r["amount_eur"]):.2f}€ · {r["note"] or ""}'
                    )
                    options.append(label)
                    by_label[label] = int(r["id"])

                sel = st.selectbox("Selecciona movimiento", options, key="del_ledger_sel")
                lid = by_label[sel]

                st.warning("Esto elimina el movimiento seleccionado. Solo PAYMENT/TOPUP/ADJUST (no partidos).")
                if st.button("Eliminar movimiento", key="btn_delete_ledger"):
                    try:
                        delete_ledger_entry(conn, lid)
                        st.success("Movimiento eliminado.")
                        st.rerun()
                    except Exception as e:
                        st.error(str(e))
        else:
            st.info("No hay jugadores aún.")

        st.divider()
        st.subheader("Admin · Borrar jugador (borra también sus partidos y movimientos)")

        players = list_players(conn)
        if not players:
            st.info("No hay jugadores.")
        else:
            name_by_id = {int(p["id"]): p["name"] for p in players}
            ids = [int(p["id"]) for p in players]

            target = st.selectbox("Jugador a borrar", ids, format_func=lambda i: name_by_id[i], key="del_player_id")

            # Info para que sepas lo que va a caer
            mcount = q1(conn, """
                              SELECT COUNT(*) AS n
                              FROM matches
                              WHERE team1_p1 = ?
                                 OR team1_p2 = ?
                                 OR team2_p1 = ?
                                 OR team2_p2 = ?
                              """, (target, target, target, target))["n"]
            lcount = q1(conn, "SELECT COUNT(*) AS n FROM ledger WHERE player_id=?", (target,))["n"]

            st.warning(f"Se borrará: {mcount} partido(s) donde aparece + {lcount} movimiento(s) directos del jugador.")

            confirm = st.checkbox("Sí, quiero borrar este jugador y TODO lo relacionado", key="del_player_confirm")
            if st.button("BORRAR jugador", key="btn_delete_player", disabled=not confirm):
                try:
                    delete_player_and_related(conn, int(target))
                    st.success("Jugador borrado.")
                    st.rerun()
                except Exception as e:
                    st.error(str(e))
