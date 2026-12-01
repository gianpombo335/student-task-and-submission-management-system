"""Command-line entry point for the local Classwork server."""

import argparse
import getpass
import os
import sqlite3
import sys
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from stms.progress import ProgressTracker
from stms.storage import Storage
from stms.web import Application


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        # Search terms and class codes should not be written to request logs.
        pass


def main():
    parser = argparse.ArgumentParser(description="Classwork: local task and submission management")
    parser.add_argument("--data-dir", default=os.environ.get("STMS_DATA_DIR", str(Path(__file__).parent / "data")),
                        help="directory for the SQLite database and uploads")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-db", help="create the database and upload directory")
    commands.add_parser("create-teacher", help="interactively create a teacher account")
    commands.add_parser("track-progress", help="track project changes while the server is stopped")
    serve = commands.add_parser("serve", help="run the local web server")
    serve.add_argument("--host", default="127.0.0.1", help="listen address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="listen port (default: 8000)")
    args = parser.parse_args()
    tracker = ProgressTracker(Path(__file__).resolve().parent, data_dir=args.data_dir)
    if args.command == "track-progress":
        if not tracker.start():
            print("Progress tracking is unavailable or already active; check permissions and data directory.")
            return 0
        print("Tracking project changes in progress.md (Ctrl+C to stop).", flush=True)
        try:
            tracker.thread.join()
        except KeyboardInterrupt:
            print("\nProgress tracker stopped.")
        finally:
            tracker.stop()
        return 0
    storage = Storage(args.data_dir)
    if args.command == "init-db":
        print(f"Database ready: {storage.db_path}")
    elif args.command == "create-teacher":
        username = input("Teacher username: ").strip()
        password = getpass.getpass("Password (at least 10 characters): ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1
        try:
            storage.create_user(username, password, "teacher")
        except (ValueError, sqlite3.IntegrityError) as error:
            print(f"Could not create teacher: {error}", file=sys.stderr)
            return 1
        print("Teacher account created.")
    else:
        if not 1 <= args.port <= 65535:
            parser.error("port must be between 1 and 65535")
        app = Application(storage)
        tracking = tracker.start()
        if not tracking:
            print("Progress tracking is unavailable or already active; check permissions and data directory.", flush=True)
        try:
            with make_server(args.host, args.port, app, server_class=ThreadedServer, handler_class=QuietHandler) as server:
                print(f"Classwork running at http://{args.host}:{args.port} (Ctrl+C to stop)", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    print("\nServer stopped.")
        finally:
            if tracking:
                tracker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
