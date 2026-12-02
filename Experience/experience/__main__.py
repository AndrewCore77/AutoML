import argparse
from contextlib import closing
import json
import os
import sys

from . import db


def main():
    parser = argparse.ArgumentParser(description="Local scientific knowledge graph for Kapso")
    parser.add_argument("--db", default=os.getenv("EXPERIENCE_DB","data/experience.sqlite3"))
    commands = parser.add_subparsers(dest="command",required=True)
    commands.add_parser("init")
    bootstrap = commands.add_parser("bootstrap", help="download verified LPWC v3 and build the search index")
    bootstrap.add_argument("--directory",default="data/lpwc")
    commands.add_parser("import-nt").add_argument("path")
    commands.add_parser("stats")
    query = commands.add_parser("search")
    query.add_argument("query")
    query.add_argument("--limit",type=int,default=10)
    query.add_argument("--embed-model",default=os.getenv("EXPERIENCE_EMBED_MODEL"))
    query.add_argument("--ollama",default="http://127.0.0.1:11434")
    query.add_argument("--freshness-weight",type=float,default=0.002)
    serve = commands.add_parser("serve")
    serve.add_argument("--host",default="127.0.0.1")
    serve.add_argument("--port",type=int,default=8765)
    serve.add_argument("--embed-model",default=os.getenv("EXPERIENCE_EMBED_MODEL"))
    serve.add_argument("--ollama",default="http://127.0.0.1:11434")
    serve.add_argument("--freshness-weight",type=float,default=0.002)
    args = parser.parse_args()
    if args.command == "serve":
        from .server import make_server
        with make_server(args.db,args.host,args.port,embed_model=args.embed_model,ollama=args.ollama,
                         freshness_weight=args.freshness_weight) as server:
            print(f"Experience listening on {args.host}:{server.server_port}",flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return
    with closing(db.connect(args.db)) as conn:
        if args.command == "init":
            result = {"database":args.db,"ready":True}
        elif args.command in {"bootstrap","import-nt"}:
            from .history import download_snapshot, import_history
            path = download_snapshot(args.directory) if args.command == "bootstrap" else args.path
            result = import_history(conn,path)
        elif args.command == "search":
            from .search import search
            from .embedding import embed, index_warning
            vector = None
            if args.embed_model:
                try:
                    vector = embed(args.query,args.embed_model,args.ollama)
                except (OSError,ValueError,KeyError,IndexError) as exc:
                    print(f"Query embedding unavailable ({exc}); using text and graph.",file=sys.stderr)
            conn.execute("BEGIN")
            if vector is not None and (warning := index_warning(conn,vector)):
                print(warning,file=sys.stderr)
                vector = None
            result = {"results":search(conn,args.query,args.limit,vector,
                                        freshness_weight=args.freshness_weight)}
        else:
            result = {t:conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("triples","docs","claims","evaluations","vectors")}
            result["document_vectors"] = result["vectors"]
            result["claim_vectors"] = conn.execute("SELECT COUNT(*) FROM claim_vectors").fetchone()[0]
            result["claim_vector_coverage_percent"] = round(
                100 * result["claim_vectors"] / result["claims"], 2) if result["claims"] else 0.0
            result["claim_vector_models"] = dict(conn.execute(
                "SELECT model,count(*) FROM claim_vectors GROUP BY model"))
            result["screened_papers"] = conn.execute("SELECT count(*) FROM paper_screenings").fetchone()[0]
            result["screened_accepted"] = conn.execute(
                "SELECT count(*) FROM paper_screenings WHERE relevant=1").fetchone()[0]
            result["screened_rejected"] = result["screened_papers"] - result["screened_accepted"]
            result["document_kinds"] = dict(conn.execute("SELECT kind,count(*) FROM docs GROUP BY kind"))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='lpwc_import'").fetchone():
                result["imports"] = [dict(row) for row in conn.execute("SELECT * FROM lpwc_import")]
        print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
