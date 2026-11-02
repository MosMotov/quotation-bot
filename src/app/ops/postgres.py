import os
import subprocess
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


class LocalPostgres:
    def __init__(self, settings, compose_root=None):
        self.url = make_url(settings.database_url)
        self.compose_root = Path(compose_root or Path.cwd()).resolve()
        if self.url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Maintenance supports the local Docker PostgreSQL service only")

    def engine(self, database=None, **kwargs):
        return create_engine(self.url.set(database=database or self.url.database), **kwargs)

    def tool(self, command, *, database=None, output=None, input_file=None, timeout=600):
        env = {**os.environ, "PGPASSWORD": self.url.password or ""}
        args = ["docker", "compose", "exec", "-T", "-e", "PGPASSWORD", "postgres", *command,
                "-h", "127.0.0.1", "-U", self.url.username, "-d", database or self.url.database]
        result = subprocess.run(args, env=env, stdin=input_file, stdout=output or subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout, cwd=self.compose_root)
        if result.returncode:
            raise RuntimeError(f"PostgreSQL {command[0]} failed; check database access and Docker")
        return result.stdout

    def verify(self, database=None):
        engine = self.engine(database)
        try:
            query = "SELECT current_database(), extract(epoch FROM pg_postmaster_start_time())::text, current_setting('server_version_num')"
            with engine.connect() as connection:
                direct = tuple(connection.execute(text(query)).one())
            docker = tuple(self.tool(["psql", "-At", "-F", "|", "-c", query], database=database, timeout=20).decode().strip().split("|"))
            if direct != docker:
                raise ValueError("DATABASE_URL does not point to this project's Docker PostgreSQL")
            return {"database": direct[0], "server_started_epoch": direct[1], "server_version_num": direct[2]}
        finally:
            engine.dispose()
