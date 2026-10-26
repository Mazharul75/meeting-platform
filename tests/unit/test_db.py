from app.db import normalize_database_url


def test_supabase_url_gets_pooler_safe_asyncpg_settings():
    url, args = normalize_database_url("postgresql://u:p@db.example:6543/postgres?sslmode=require")
    assert url.startswith("postgresql+asyncpg://") and "sslmode" not in url
    assert args["ssl"] == "require"
    assert args["statement_cache_size"] == 0 and args["prepared_statement_cache_size"] == 0  # pgbouncer
    assert args["command_timeout"] == 30
    assert args["prepared_statement_name_func"]() != args["prepared_statement_name_func"]()


def test_sqlite_url_is_left_alone():
    url, args = normalize_database_url("sqlite+aiosqlite:///./dev.db")
    assert url == "sqlite+aiosqlite:///./dev.db" and args == {}
