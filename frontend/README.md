# Campaign review

A read-only browser view of one saved run: 500 decisions, the options behind each one, the creatives, and the evaluator's verdict. It never plans, spends, or writes.

It needs a run directory of `case_*.json` traces. The default is `code/traces/m7-replay-policyfix`, which is a local artifact and is not in Git. Verdicts come from `evaluation/evaluation.md` inside the same run directory.

## Run it

From the repository root:

```text
python -m pip install -r code/requirements-ui.txt
npm --prefix frontend ci
npm --prefix frontend run build
python code/server.py
```

Open http://127.0.0.1:8000. Use `--traces <directory>` for another run and `--port` for another port. The server listens on this computer only because it has no login.

For live reload while editing, keep the server running and start `npm --prefix frontend run dev`.

## Keys

`J` and `K` move through the filtered cases. `/` jumps to search.
