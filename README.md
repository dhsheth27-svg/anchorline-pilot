# Anchorline pilot

News-driven paper-trading system (Mesa end-term build). Full README comes in Phase 11.

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in keys
.venv/bin/python -m pytest -q
.venv/bin/python -m anchorline check
```
