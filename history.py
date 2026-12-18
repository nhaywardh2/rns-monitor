"""Incremental headline archive. SQLite for local runs, existing Postgres on Render."""
import sqlite3
from contextlib import contextmanager
from datetime import timedelta


class History:
    def __init__(self, url, path):
        self.url, self.path = url, path
        self.backend = "postgres" if url else "sqlite"
        self.error = None
        self.ready = False

    @contextmanager
    def connection(self):
        if self.url:
            import psycopg
            db = psycopg.connect(self.url, connect_timeout=5, options="-c statement_timeout=10000")
        else:
            db = sqlite3.connect(self.path, timeout=5)
        try:
            if not self.ready:
                db.execute("""CREATE TABLE IF NOT EXISTS rns_history (
                    day TEXT NOT NULL, identifier TEXT NOT NULL, clock TEXT NOT NULL,
                    ticker TEXT, company TEXT, headline TEXT, url TEXT, category TEXT,
                    PRIMARY KEY (day, identifier))""")
                db.commit()
                self.ready = True
            yield db
            db.commit()
            self.error = None
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def sql(self, query):
        return query.replace("?", "%s") if self.url else query

    def save(self, rows, today):
        with self.connection() as db:
            db.cursor().executemany(self.sql("""INSERT INTO rns_history
                (day,identifier,clock,ticker,company,headline,url,category)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT (day,identifier) DO UPDATE SET
                clock=excluded.clock, ticker=excluded.ticker, company=excluded.company,
                headline=excluded.headline, url=excluded.url, category=excluded.category"""), rows)
            db.execute(self.sql("DELETE FROM rns_history WHERE day < ?"),
                       ((today - timedelta(days=365)).isoformat(),))

    def search(self, query, start, end, offset, category=""):
        term = "%" + query.strip().lower().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        # Apply the category before pagination so older matches are not missed.
        params = [start.isoformat(), end.isoformat(), term]
        statement = """SELECT day, clock, ticker, company, headline, url, category
            FROM rns_history WHERE day BETWEEN ? AND ?
            AND LOWER(COALESCE(ticker,'') || ' ' || company || ' ' || headline) LIKE ? ESCAPE '!'"""
        if category:
            statement += " AND category = ?"
            params.append(category)
        statement += " ORDER BY day DESC, clock DESC, identifier LIMIT 101 OFFSET ?"
        params.append(offset)
        with self.connection() as db:
            rows = db.execute(self.sql(statement), params).fetchall()
        keys = ("day", "time", "ticker", "company", "headline", "url", "category")
        return {"rows": [dict(zip(keys, row)) for row in rows[:100]], "more": len(rows) > 100,
                "storage": self.backend}
