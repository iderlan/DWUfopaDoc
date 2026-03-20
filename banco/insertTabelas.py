import os
import glob
import re
import hashlib
import unicodedata
import pandas as pd
import pyodbc
import traceback
from datetime import datetime
from decimal import Decimal, InvalidOperation

# =========================================================
# CONFIGURAÇÕES GERAIS
# =========================================================

CONN_STR = "DSN=PostgreSQL;UID=postgres;PWD=1212"

DEFAULT_SCHEMA = "dw"
VARCHAR_LEN = 45

HASH_COL_NAME = "hash_code"
INSERT_DATE_COL = "insert_date"

# Tabelas que DEVEM guardar histórico
WITH_HISTORY = ["cursos"]

MAX_PG_IDENTIFIER_LEN = 63
SUFFIX_LEN = 3  # _00
BASE_MAX_LEN = MAX_PG_IDENTIFIER_LEN - SUFFIX_LEN

INT_MIN = -2147483648
INT_MAX = 2147483647

# =========================================================
# LOG
# =========================================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, "log.txt")

def debug(msg):
    timestamped = f"[{datetime.now().isoformat()}] [DEBUG] {msg}"
    print(timestamped)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(timestamped + "\n")
    except Exception:
        # Em caso extremo, não interromper o processo por falha de log
        pass

# =========================================================
# SANITIZAÇÃO DE IDENTIFICADORES
# =========================================================

def sanitize_identifier(name: str) -> str:
    name = unicodedata.normalize("NFKD", name)
    name = name.encode("ascii", "ignore").decode("ascii")
    name = name.lower().strip()
    name = re.sub(r"[^a-z0-9]+", "_", name)
    name = re.sub(r"_+", "_", name)
    name = name.strip("_")

    if not name:
        name = "col"
    if name[0].isdigit():
        name = "_" + name

    return name

# =========================================================
# HASH
# =========================================================

def compute_hash(row_dict, columns):
    joined = "||".join("" if row_dict[c] is None else str(row_dict[c]) for c in columns)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()

# =========================================================
# METADADOS
# =========================================================

def list_all_tables(cursor):
    cursor.execute("""
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
    """)
    tables = {}
    for schema, table in cursor.fetchall():
        tables.setdefault(schema, []).append(table)
    return tables

# =========================================================
# DDL BÁSICO (RAW)
# =========================================================

def ensure_schema(cursor, schema):
    cursor.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}";')

def drop_table(cursor, schema, table):
    cursor.execute(f'DROP TABLE IF EXISTS "{schema}"."{table}" CASCADE;')

def create_raw_table(cursor, schema, table, columns):
    cols = [f'"{c}" VARCHAR({VARCHAR_LEN})' for c in columns]
    cols.append(f'"{INSERT_DATE_COL}" TIMESTAMP DEFAULT NOW()')
    cols.append(f'"{HASH_COL_NAME}" VARCHAR(64)')
    sql = f'CREATE TABLE "{schema}"."{table}" ({", ".join(cols)});'
    debug(sql)
    cursor.execute(sql)

# =========================================================
# INSERT
# =========================================================

def hash_exists(cursor, schema, table, h):
    cursor.execute(
        f'SELECT 1 FROM "{schema}"."{table}" WHERE "{HASH_COL_NAME}" = ? LIMIT 1',
        (h,)
    )
    return cursor.fetchone() is not None

def insert_batch(cursor, schema, table, columns, rows):
    cols = columns + [INSERT_DATE_COL, HASH_COL_NAME]
    sql = f'''
        INSERT INTO "{schema}"."{table}"
        ({", ".join(f'"{c}"' for c in cols)})
        VALUES ({", ".join("?" for _ in cols)});
    '''
    debug(sql)

    data = []
    for r in rows:
        vals = [r[c] for c in columns]
        vals.append(datetime.now())
        vals.append(r[HASH_COL_NAME])
        data.append(tuple(vals))

    cursor.fast_executemany = True
    cursor.executemany(sql, data)

# =========================================================
# LEITURA DE ARQUIVOS
# =========================================================

def read_file(filepath):
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".xlsx":
        return pd.read_excel(filepath, dtype=str)
    if ext == ".csv":
        return pd.read_csv(filepath, dtype=str, sep=",", encoding="utf-8")
    raise ValueError("Formato não suportado")

# =========================================================
# REGEX DE TIPOS
# =========================================================

RE_INT = re.compile(r"^-?\d+$")
RE_FLOAT = re.compile(r"^-?\d+\.\d+$")

RE_DATE = re.compile(
    r"^\d{4}-\d{2}-\d{2}$|^\d{2}/\d{2}/\d{4}$"
)

RE_TIME = re.compile(
    r"^\d{2}:\d{2}(:\d{2})?$"
)

RE_DATETIME = re.compile(
    r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$"
)

# =========================================================
# AUXILIARES DE VALIDAÇÃO (SEGURANÇA DE CAST)
# =========================================================

def all_match_regex(values, regex):
    if len(values) == 0:
        return False
    return values.map(lambda x: bool(regex.match(x))).all()

def is_safe_integer_series(values):
    """
    Verifica se todos os valores são inteiros e escolhe entre INTEGER e BIGINT.
    Retorna: "INTEGER" | "BIGINT" | None (se não for inteiro)
    """
    if values.empty:
        return None

    if not values.map(lambda x: bool(RE_INT.match(x))).all():
        return None

    try:
        ints = [int(v) for v in values]
    except Exception:
        return None

    max_abs = max(abs(i) for i in ints) if ints else 0
    if max_abs <= INT_MAX:
        if all(INT_MIN <= i <= INT_MAX for i in ints):
            return "INTEGER"
    return "BIGINT"

def is_safe_numeric_series(values):
    """
    Verifica se todos os valores são numéricos (inteiro ou decimal).
    Retorna True/False.
    """
    if values.empty:
        return False
    def try_decimal(x):
        try:
            Decimal(x)
            return True
        except (InvalidOperation, ValueError):
            return False
    return values.map(lambda x: try_decimal(x)).all()

def is_safe_date_series(values):
    if values.empty:
        return False
    parsed = pd.to_datetime(values, errors="coerce", dayfirst=False, infer_datetime_format=True)
    return parsed.notna().all()

def is_safe_time_series(values):
    if values.empty:
        return False
    parsed = pd.to_datetime(values, errors="coerce", format="%H:%M", exact=False)
    return parsed.notna().all()

def is_safe_timestamp_series(values):
    if values.empty:
        return False
    parsed = pd.to_datetime(values, errors="coerce", infer_datetime_format=True)
    return parsed.notna().all()

# =========================================================
# INFERÊNCIA DE TIPOS (CONSERVADORA + MELHORIAS)
# =========================================================

def infer_column_type(col_name, series: pd.Series):
    """
    Inferência conservadora com distinção INTEGER / BIGINT.
    Retorna um dos: "INTEGER", "BIGINT", "NUMERIC", "TIMESTAMP", "DATE", "TIME", "TEXT", "VARCHAR"
    """
    values = series.dropna().astype(str)

    if values.empty:
        return "VARCHAR"

    if values.map(len).max() > VARCHAR_LEN:
        return "TEXT"

    int_check = is_safe_integer_series(values)
    if col_name.startswith("id") and int_check:
        return int_check

    if int_check:
        return int_check

    if values.map(lambda x: bool(RE_INT.match(x) or RE_FLOAT.match(x))).all():
        if values.map(lambda x: "." in x).any():
            if is_safe_numeric_series(values):
                return "NUMERIC"
            else:
                return "VARCHAR"
        else:
            int_check2 = is_safe_integer_series(values)
            if int_check2:
                return int_check2

    if is_safe_timestamp_series(values):
        return "TIMESTAMP"
    if all_match_regex(values, RE_DATETIME):
        return "TIMESTAMP"
    if is_safe_date_series(values):
        return "DATE"
    if all_match_regex(values, RE_DATE):
        return "DATE"
    if is_safe_time_series(values) or all_match_regex(values, RE_TIME):
        return "TIME"

    return "VARCHAR"

# =========================================================
# ALTERAÇÃO SEGURA DE TIPO (APLICAR SOMENTE SE 100% SEGURO)
# =========================================================

def apply_typing_layer(cursor, schema, table, df, columns):
    """
    Para cada coluna inferida, confirmamos via validação local (df) que
    todos os valores podem ser convertidos para o tipo inferido.
    Só então executamos ALTER TABLE.
    """
    debug(f"Analisando tipagem → {schema}.{table}")

    for col in columns:
        inferred = infer_column_type(col, df[col])
        debug(f"Inferido para coluna '{col}': {inferred}")

        if inferred == "VARCHAR":
            debug(f"Coluna {col}: inferido VARCHAR — pulando ALTER.")
            continue

        safe = False
        final_type = inferred

        if inferred in ("INTEGER", "BIGINT"):
            int_kind = is_safe_integer_series(df[col].dropna().astype(str))
            if int_kind == "INTEGER":
                final_type = "INTEGER"
                safe = True
            elif int_kind == "BIGINT":
                final_type = "BIGINT"
                safe = True
            else:
                debug(f"Coluna {col}: valores não são inteiros seguros -> manter VARCHAR")
                safe = False

        elif inferred == "NUMERIC":
            if is_safe_numeric_series(df[col].dropna().astype(str)):
                final_type = "NUMERIC"
                safe = True
            else:
                debug(f"Coluna {col}: NUMERIC inferido mas parse falhou -> manter VARCHAR")
                safe = False

        elif inferred == "TIMESTAMP":
            if is_safe_timestamp_series(df[col].dropna().astype(str)):
                final_type = "TIMESTAMP"
                safe = True
            else:
                debug(f"Coluna {col}: TIMESTAMP inferido mas parse falhou -> manter VARCHAR")
                safe = False

        elif inferred == "DATE":
            if is_safe_date_series(df[col].dropna().astype(str)):
                final_type = "DATE"
                safe = True
            else:
                debug(f"Coluna {col}: DATE inferido mas parse falhou -> manter VARCHAR")
                safe = False

        elif inferred == "TIME":
            if is_safe_time_series(df[col].dropna().astype(str)):
                final_type = "TIME"
                safe = True
            else:
                debug(f"Coluna {col}: TIME inferido mas parse falhou -> manter VARCHAR")
                safe = False

        elif inferred == "TEXT":
            final_type = "TEXT"
            safe = True

        if not safe:
            debug(f"Coluna {col}: alteração NÃO segura → mantendo VARCHAR.")
            continue

        if final_type == "TEXT":
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE TEXT;
            '''
        elif final_type in ("INTEGER", "BIGINT"):
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE {final_type}
                USING NULLIF("{col}", '')::{final_type};
            '''
        elif final_type == "NUMERIC":
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE NUMERIC
                USING NULLIF("{col}", '')::NUMERIC;
            '''
        elif final_type == "TIMESTAMP":
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE TIMESTAMP
                USING NULLIF("{col}", '')::TIMESTAMP;
            '''
        elif final_type == "DATE":
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE DATE
                USING NULLIF("{col}", '')::DATE;
            '''
        elif final_type == "TIME":
            sql = f'''
                ALTER TABLE "{schema}"."{table}"
                ALTER COLUMN "{col}" TYPE TIME
                USING NULLIF("{col}", '')::TIME;
            '''
        else:
            debug(f"Coluna {col}: tipo final {final_type} não tratado explicitamente, pulando.")
            continue

        try:
            debug(f"Executando ALTER seguro para coluna {col}: {final_type}")
            debug(sql.strip())
            cursor.execute(sql)
            debug(f"ALTER aplicado com sucesso em {schema}.{table}.{col} → {final_type}")
        except Exception as e:
            debug(f"Falha ao aplicar ALTER em coluna {col}; mantendo VARCHAR. Erro: {e}")

# =========================================================
# PROCESSAMENTO PRINCIPAL
# =========================================================

def process_file(cursor, filepath, schema, all_tables):
    table = sanitize_identifier(os.path.splitext(os.path.basename(filepath))[0])
    debug(f"Arquivo → {schema}.{table}")

    df = read_file(filepath)
    if df.empty:
        debug("Arquivo vazio — pulando.")
        return

    columns = []
    col_map = {}
    name_counter = {}

    for c in df.columns:
        base = sanitize_identifier(str(c))

        if len(base) <= MAX_PG_IDENTIFIER_LEN and base not in columns:
            final = base
        else:
            short = base[:BASE_MAX_LEN]
            idx = name_counter.get(short, 0)
            final = f"{short}_{idx:02d}"
            name_counter[short] = idx + 1

        columns.append(final)
        col_map[c] = final

    df.rename(columns=col_map, inplace=True)

    exists = table in all_tables.get(schema, [])

    if exists and table not in WITH_HISTORY:
        drop_table(cursor, schema, table)
        exists = False

    rows = []
    for _, row in df.iterrows():
        rd = {}
        for c in columns:
            v = row.get(c)
            rd[c] = None if pd.isna(v) or v == "" else str(v)[:VARCHAR_LEN]
        rd[HASH_COL_NAME] = compute_hash(rd, columns)
        rows.append(rd)

    if not exists:
        create_raw_table(cursor, schema, table, columns)
        insert_batch(cursor, schema, table, columns, rows)
        try:
            apply_typing_layer(cursor, schema, table, df, columns)
        except Exception as e:
            debug(f"Erro durante apply_typing_layer em {schema}.{table}: {e}")
        debug(f"{len(rows)} linhas inseridas")
    else:
        new_rows = [r for r in rows if not hash_exists(cursor, schema, table, r[HASH_COL_NAME])]
        if new_rows:
            insert_batch(cursor, schema, table, columns, new_rows)
        debug(f"{len(new_rows)} novas linhas (histórico)")

# =========================================================
# MAIN
# =========================================================

def main():
    conn = pyodbc.connect(CONN_STR, autocommit=False)
    cursor = conn.cursor()

    base = os.path.dirname(os.path.abspath(__file__))

    try:
        ensure_schema(cursor, DEFAULT_SCHEMA)
        all_tables = list_all_tables(cursor)

        root_files = (
            glob.glob(os.path.join(base, "*.xlsx")) +
            glob.glob(os.path.join(base, "*.csv"))
        )

        for f in root_files:
            if os.path.basename(f).startswith("~$"):
                continue
            process_file(cursor, f, DEFAULT_SCHEMA, all_tables)
            conn.commit()

        for entry in os.scandir(base):
            if not entry.is_dir():
                continue

            files = (
                glob.glob(os.path.join(entry.path, "*.xlsx")) +
                glob.glob(os.path.join(entry.path, "*.csv"))
            )

            if not files:
                continue

            schema = sanitize_identifier(entry.name)
            ensure_schema(cursor, schema)
            all_tables = list_all_tables(cursor)

            for f in files:
                if os.path.basename(f).startswith("~$"):
                    continue
                process_file(cursor, f, schema, all_tables)
                conn.commit()

    except Exception:
        traceback.print_exc()
        conn.rollback()
    finally:
        cursor.close()
        conn.close()
        debug("Finalizado")

if __name__ == "__main__":
    main()
