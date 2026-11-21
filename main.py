"""
main.py: CLI.
    python indexer.py /path/to/repo
    REPO_PATH=/path/to/repo python main.py "how does authentication work?"
Needs ANTHROPIC_API_KEY in .env or the environment.
"""
import os
import sys
from dotenv import load_dotenv
load_dotenv()

import agent

if __name__ == "__main__":
    question = " ".join(sys.argv[1:]) or "How does this codebase work at a high level?"
    ctx = {"index_file": "index.pkl", "call_graph_file": "call_graph.json",
           "repo_path": os.environ.get("REPO_PATH", ".")}
    print(f"Question: {question}\n{'=' * 60}")
    for ev in agent.run_agent_stream(question, ctx):
        if ev["type"] == "tool_call":
            print(f"\n[tool] {ev['tool']}({ev['input']})")
        elif ev["type"] == "tool_result":
            print(f"       -> {ev['count']} result(s)")
        elif ev["type"] == "text":
            print(ev["delta"], end="", flush=True)
        elif ev["type"] == "error":
            sys.exit(f"\nerror: {ev['message']}")
    print()
