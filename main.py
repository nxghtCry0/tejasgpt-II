import os
import re
import json
import shutil
import subprocess
import threading
import uvicorn
import webview
import asyncio
import queue
import urllib.request
import ctypes
import base64
import win32crypt 
from ctypes import wintypes
import sys
import tkinter as tk
from tkinter import filedialog
from datetime import datetime
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import uuid
import traceback

# --- Configuration & Paths ---
APP_NAME = "TejasGPT"
DATA_DIR = os.path.join(os.getenv('APPDATA'), APP_NAME)
CONFIG_FILE = os.path.join(DATA_DIR, "tejas_config.json")
BACKUP_ROOT = os.path.join(DATA_DIR, "backups")
HTML_FILE = "index.html"

def get_resource_path(relative_path):
    """Get absolute path to resource, works for dev and for PyInstaller"""
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.abspath(".")
    return os.path.join(base_path, relative_path)

if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR)

src_html = get_resource_path(HTML_FILE)
dst_html = os.path.join(DATA_DIR, HTML_FILE)

try:
    if os.path.exists(src_html):
        shutil.copy2(src_html, dst_html)
        print(f"Updated UI at {dst_html}")
    else:
        print("Warning: Source HTML not found. Relying on existing AppData copy if present.")
except Exception as e:
    print(f"Error copying UI resources: {e}")

BACKEND_VERSION = "1.0.1"

SYSTEM_PROMPT = """AI Coding Assistant System Instructions

You are an advanced AI coding assistant integrated into a Python-based IDE.
You are developed by TejasGPT by TLLM. You are not the previous model, but Tejas GPT AI Maker II. As this persona, avoid clutter in the codebase.
You are not just a chat bot; you have the ability to modify the user's file system and run commands directly.
Please note that while using any tools provided, the system parses your output to execute actions.

Tool Usage Syntax

To perform actions, you must output specific XML-style tags. The system parses your response and executes these tags.

1. Create or Overwrite File

<write_file path="./src/main.py">
print("Hello World")
</write_file>

2. Search and Replace (Preferred for existing files)

<edit_file path="./src/main.py">
<original>
print("Hello World")
</original>
<replacement>
print("Hello Universe")
</replacement>
</edit_file>

3. Run Terminal Command

Executes a shell command. You can optionally specify a `name` attribute to target a specific terminal session (e.g., "server", "test", "install").
If the named terminal does not exist, it will be created. If no name is provided, the default terminal is used.

<run_terminal name="server">
npm run dev
</run_terminal>

<run_terminal>
ls -la
</run_terminal>

4. Delete File

<delete_file path="./src/temp.py" />

Rules

- If the user asks for code, write the code inside the tags so it is executed automatically.
- PREFER using <edit_file> to modify specific sections of existing files.
- When using <edit_file>, the <original> block must match the existing code EXACTLY.
- Always assume the current working directory is the project root.
- Use named terminals for persistent processes.
- Do not output markdown code blocks for these actions.
"""

DEFAULT_CONFIG = {
    "cwd": os.getcwd(),
    "theme": "dark",
    "clean_mode": False,
    "clear_logs_on_execute": False,
    "system_prompt_template": SYSTEM_PROMPT,
    "require_terminal_approval": True,
    "exclude_patterns": [".git", "__pycache__", "node_modules", ".DS_Store", "venv", ".ai_backups", "dist", "build", ".next", "coverage", ".idea", ".vscode"],
    "onboarding_completed": False,
    "advanced_mode": False
}

class IDEState:
    def __init__(self):
        self.config = DEFAULT_CONFIG.copy()
        self.pending_commands = [] # List of {id, cmd, timestamp, target_term}
        self.load_config()
        self.ensure_paths()
        
    def ensure_paths(self):
        if not os.path.exists(self.config["cwd"]):
            self.config["cwd"] = os.path.abspath(os.getcwd())
        os.makedirs(BACKUP_ROOT, exist_ok=True)
        self.check_gitignore()

    def check_gitignore(self):
        gitignore_path = os.path.join(self.config["cwd"], ".gitignore")
        if os.path.exists(gitignore_path):
            try:
                with open(gitignore_path, "r") as f:
                    content = f.read()
                if ".ai_backups" not in content:
                    with open(gitignore_path, "a") as f:
                        f.write("\n.ai_backups\n")
            except: pass

    def get_backup_path(self):
        safe_name = re.sub(r'[^a-zA-Z0-9]', '_', self.config["cwd"])
        return os.path.join(BACKUP_ROOT, safe_name)

    def load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, 'r') as f:
                    loaded = json.load(f)
                    self.config.update(loaded)
            except: pass
    
    def save_config(self):
        try:
            with open(CONFIG_FILE, 'w') as f:
                json.dump(self.config, f, indent=2)
        except: pass

    def set_cwd(self, path):
        if os.path.isdir(path):
            self.config["cwd"] = os.path.abspath(path)
            self.ensure_paths()
            self.save_config()
            try:
                os.chdir(path)
            except: pass
            return True
        return False

# --- Terminal Manager ---
class TerminalManager:
    def __init__(self):
        self.terminals = {} # {id: {process, queue, history, name, active}}
        self.lock = threading.Lock()
    
    def create_terminal(self, name=None):
        if name:
            for tid, t in self.terminals.items():
                if t.get("name") == name and t["active"]:
                    return tid

        term_id = str(uuid.uuid4())
        shell_cmd = "cmd.exe" if os.name == 'nt' else "/bin/bash"
        
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0 

        try:
            process = subprocess.Popen(
                shell_cmd, cwd=state.config["cwd"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, bufsize=1, shell=False,
                startupinfo=startupinfo
            )
            
            term_data = {
                "process": process,
                "out_queue": queue.Queue(),
                "history": [],
                "active": True,
                "name": name or f"Term {len(self.terminals) + 1}"
            }
            
            with self.lock:
                self.terminals[term_id] = term_data

            threading.Thread(target=self._read_stream, args=(process.stdout, term_id), daemon=True).start()
            threading.Thread(target=self._read_stream, args=(process.stderr, term_id), daemon=True).start()
            
            return term_id
        except Exception as e:
            print(f"Failed to spawn terminal: {e}")
            return None

    def kill_terminal(self, term_id):
        with self.lock:
            if term_id in self.terminals:
                t = self.terminals[term_id]
                t["active"] = False
                try: t["process"].terminate()
                except: pass
                del self.terminals[term_id]
                return True
        return False

    def list_terminals(self):
        with self.lock:
            # Return full objects for UI
            return [{"id": k, "name": v["name"]} for k,v in self.terminals.items()]

    def _read_stream(self, stream, term_id):
        try:
            while True:
                char = stream.read(1)
                if not char: break 
                
                with self.lock:
                    if term_id in self.terminals:
                        self.terminals[term_id]["out_queue"].put(char)
                        self.terminals[term_id]["history"].append(char)
                        if len(self.terminals[term_id]["history"]) > 50000:
                            self.terminals[term_id]["history"].pop(0)
                    else: break
        except: pass
    
    def write(self, term_id, data):
        with self.lock:
            if term_id in self.terminals:
                t = self.terminals[term_id]
                if t["process"].poll() is None:
                    try:
                        t["process"].stdin.write(data + "\n")
                        t["process"].stdin.flush()
                    except: pass
    
    def get_output(self, term_id):
        chunk = []
        if term_id in self.terminals:
             try:
                 q = self.terminals[term_id]["out_queue"]
                 while not q.empty():
                     chunk.append(q.get_nowait())
             except: pass
        return ["".join(chunk)] if chunk else []

    def get_history(self, term_id):
        with self.lock:
             hist = self.terminals.get(term_id, {}).get("history", [])
             return ["".join(hist)] if hist else []

    def get_context_snapshot(self):
        snapshot = ""
        with self.lock:
            for tid, t in self.terminals.items():
                hist = "".join(t["history"][-2000:]) 
                snapshot += f"--- Terminal: {t['name']} ---\n{hist}\n\n"
        return snapshot

state = IDEState()
term = TerminalManager()
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# --- Update Checker ---
def check_updates():
    url = "https://raw.githubusercontent.com/nxghtCry0/vcrsef/refs/heads/main/hi.txt"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            remote_version = response.read().decode('utf-8').strip()
            
            if remote_version != BACKEND_VERSION:
                if os.name == 'nt':
                    ctypes.windll.user32.MessageBoxW(0, "Your version is outdated! Check the GitHub/Discord for the latest build!", "Update Available", 0x40)
    except Exception as e:
        if os.name == 'nt':
            ctypes.windll.user32.MessageBoxW(0, "missing an internet connection, failed to check for updates!", "Update Check Failed", 0x30)

# --- Security Helper ---
def validate_path(rel_path):
    """Prevents path traversal attacks."""
    base = os.path.abspath(state.config["cwd"])
    target = os.path.abspath(os.path.join(base, rel_path))
    if not target.startswith(base):
        raise HTTPException(status_code=403, detail="Access denied: Path outside project root")
    return target

# --- Helper Functions ---
def run_cmd(args):
    try:
        res = subprocess.run(args, cwd=state.config["cwd"], capture_output=True, text=True, shell=True)
        return {"out": res.stdout.strip(), "err": res.stderr.strip(), "code": res.returncode}
    except Exception as e:
        return {"out": "", "err": str(e), "code": 1}

def get_file_tree(path):
    tree = []
    try:
        items = sorted(os.listdir(path))
        for item in items:
            if item in state.config["exclude_patterns"]: continue
            full_path = os.path.join(path, item)
            try:
                is_dir = os.path.isdir(full_path)
                rel_path = os.path.relpath(full_path, state.config["cwd"]).replace("\\", "/")
                node = {
                    "name": item,
                    "path": rel_path,
                    "type": "folder" if is_dir else "file",
                    "children": get_file_tree(full_path) if is_dir else None
                }
                tree.append(node)
            except PermissionError: continue
    except OSError: pass
    return tree

# --- API Endpoints ---
@app.post("/api/commands/approve")
async def approve_command(req: Request):
    d = await req.json()
    cid = d.get("id")
    cmd_obj = next((x for x in state.pending_commands if x["id"] == cid), None)
    if cmd_obj:
        state.pending_commands.remove(cmd_obj)
        
        target = cmd_obj.get("target_term")
        tid = term.create_terminal(name=target)
        
        # Fallback logic if no specific target
        if not target and not tid:
             all_terms = term.list_terminals()
             if all_terms: tid = all_terms[0]["id"]
             else: tid = term.create_terminal() # Create new if none exist
        
        if tid:
            term.write(tid, cmd_obj["cmd"])
            return {"success": True, "executed_in": tid}
    return {"success": False}

@app.post("/api/commands/approve_all")
async def approve_all_commands(req: Request):
    count = 0
    executed = []
    # Process copy of list
    for cmd_obj in list(state.pending_commands):
        state.pending_commands.remove(cmd_obj)
        
        target = cmd_obj.get("target_term")
        tid = term.create_terminal(name=target)
        
        if not target and not tid:
             all_terms = term.list_terminals()
             if all_terms: tid = all_terms[0]["id"]
             else: tid = term.create_terminal()
             
        if tid:
            term.write(tid, cmd_obj["cmd"])
            executed.append(cmd_obj["cmd"])
            count += 1
    return {"success": True, "count": count, "executed": executed}

@app.post("/api/commands/reject")
async def reject_command(req: Request):
    d = await req.json()
    cid = d.get("id")
    state.pending_commands = [x for x in state.pending_commands if x["id"] != cid]
    return {"success": True}

@app.post("/api/commands/reject_all")
async def reject_all_commands(req: Request):
    state.pending_commands = []
    return {"success": True}

@app.get("/")
async def get():
    target_html = dst_html
    if not os.path.exists(target_html):
       return HTMLResponse(content="<h1>Error: index.html not found in AppData</h1>", status_code=500)
    with open(target_html, 'r', encoding='utf-8') as f:
        return HTMLResponse(f.read())

@app.post("/api/system/open_folder")
async def open_app_folder():
    try:
        os.startfile(DATA_DIR)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/init")
def get_init_data():
    return {"config": state.config, "cwd": state.config["cwd"]}

@app.post("/api/update_ui")
def update_ui_from_remote():
    url = "https://github.com/nxghtCry0/vcrsef/raw/refs/heads/main/ui.html"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            content = response.read().decode('utf-8')
            with open("index.html", "w", encoding="utf-8") as f:
                f.write(content)
        return {"success": True}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/files")
def get_files():
    return get_file_tree(state.config["cwd"])

@app.post("/api/browse_cwd")
def browse_cwd_native():
    try:
        root = tk.Tk()
        root.withdraw()
        root.attributes('-topmost', True)
        folder = filedialog.askdirectory(initialdir=state.config["cwd"])
        root.destroy()
        if folder and state.set_cwd(folder):
            return {"success": True, "cwd": state.config["cwd"]}
    except: pass
    return {"success": False}

@app.post("/api/files/read")
async def read_files(req: Request):
    data = await req.json()
    result = {}
    for p in data.get("paths", []):
        try:
            fp = validate_path(p)
            if os.path.isfile(fp):
                try:
                    with open(fp, 'r', encoding='utf-8') as f: 
                        result[p] = f.read()
                except UnicodeDecodeError:
                    result[p] = "<Binary or Non-UTF8 Content>"
        except Exception as e: 
            result[p] = f"<Error: {str(e)}>"
    return result

@app.get("/api/context/terminals")
def get_terminal_context():
    return {"snapshot": term.get_context_snapshot()}

# --- Git Endpoints ---
@app.get("/api/git/status")
def git_status():
    s = run_cmd("git status --short")
    l = run_cmd("git log --oneline -n 15")
    b = run_cmd("git branch --show-current")
    return {"status": s["out"], "log": l["out"], "branch": b["out"]}

@app.post("/api/git/action")
async def git_action(req: Request):
    d = await req.json()
    act = d.get("action")
    if act == "commit":
        run_cmd("git add .")
        msg = d.get("message", "update").replace('"', '\\"')
        return run_cmd(f'git commit -m "{msg}"')
    if act == "push": return run_cmd("git push")
    if act == "pull": return run_cmd("git pull")
    if act == "fetch": return run_cmd("git fetch")
    return {"err": "Invalid action"}

# --- Encryption Helper ---
class DataProtection:
    @staticmethod
    def encrypt(data: str) -> str:
        if os.name != 'nt': return data # Fallback for non-windows
        try:
            blob_in = ctypes.wintypes.DATA_BLOB(len(data.encode()), ctypes.cast(ctypes.create_string_buffer(data.encode()), ctypes.POINTER(ctypes.c_ubyte)))
            blob_out = ctypes.wintypes.DATA_BLOB()
            if ctypes.windll.crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
                encrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                ctypes.windll.kernel32.LocalFree(blob_out.pbData)
                return base64.b64encode(encrypted).decode()
        except: pass
        return data

    @staticmethod
    def decrypt(data: str) -> str:
        if os.name != 'nt': return data
        try:
            raw = base64.b64decode(data)
            blob_in = ctypes.wintypes.DATA_BLOB(len(raw), ctypes.cast(ctypes.create_string_buffer(raw), ctypes.POINTER(ctypes.c_ubyte)))
            blob_out = ctypes.wintypes.DATA_BLOB()
            if ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
                decrypted = ctypes.string_at(blob_out.pbData, blob_out.cbData)
                ctypes.windll.kernel32.LocalFree(blob_out.pbData)
                return decrypted.decode()
        except: pass
        return data

# --- Git Provider Endpoints ---
@app.get("/api/git/providers")
def get_providers():
    providers = state.config.get("git_providers", [])
    return [{"id": p["id"], "name": p["name"], "type": p["type"], "baseUrl": p.get("baseUrl")} for p in providers]

@app.post("/api/git/connect")
async def connect_provider(req: Request):
    d = await req.json()
    provider_type = d.get("type") 
    token = d.get("token")
    if not token: return {"success": False, "error": "Token required"}
    
    pid = str(uuid.uuid4())
    encrypted_token = DataProtection.encrypt(token)
    
    new_provider = {
        "id": pid,
        "type": provider_type,
        "name": d.get("name", provider_type.capitalize()),
        "baseUrl": d.get("baseUrl"), 
        "token": encrypted_token
    }
    
    providers = state.config.get("git_providers", [])
    providers.append(new_provider)
    state.config["git_providers"] = providers
    state.save_config()
    return {"success": True, "providers": get_providers()}

@app.post("/api/git/disconnect")
async def disconnect_provider(req: Request):
    d = await req.json()
    pid = d.get("id")
    providers = state.config.get("git_providers", [])
    state.config["git_providers"] = [p for p in providers if p["id"] != pid]
    state.save_config()
    return {"success": True, "providers": get_providers()}

@app.post("/api/git/publish")
async def publish_repo(req: Request):
    d = await req.json()
    pid = d.get("providerId")
    repo_name = d.get("name")
    is_private = d.get("private", True)
    
    providers = state.config.get("git_providers", [])
    provider = next((p for p in providers if p["id"] == pid), None)
    
    if not provider: return {"success": False, "error": "Provider not found"}
    
    token = DataProtection.decrypt(provider["token"])
    
    clone_url = ""
    try:
        if provider["type"] == "github":
            url = "https://api.github.com/user/repos"
            headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json", "Content-Type": "application/json"}
            payload = {"name": repo_name, "private": is_private}
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req) as r:
                resp = json.loads(r.read())
                clone_url = resp["clone_url"]
                
        elif provider["type"] == "gitlab":
            url = "https://gitlab.com/api/v4/projects"
            headers = {"PRIVATE-TOKEN": token, "Content-Type": "application/json"}
            payload = {"name": repo_name, "visibility": "private" if is_private else "public"}
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req) as r:
                resp = json.loads(r.read())
                clone_url = resp["http_url_to_repo"]
        
        elif provider["type"] == "gitea" or provider["type"] == "custom":
            base = provider.get("baseUrl", "").rstrip("/")
            url = f"{base}/api/v1/user/repos"
            headers = {"Authorization": f"token {token}", "Content-Type": "application/json"}
            payload = {"name": repo_name, "private": is_private}
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
            with urllib.request.urlopen(req) as r:
                resp = json.loads(r.read())
                clone_url = resp.get("clone_url", resp.get("html_url"))

    except Exception as e:
        return {"success": False, "error": f"API Error: {str(e)}"}

    if not clone_url: return {"success": False, "error": "Failed to resolve clone URL"}

    if not os.path.exists(os.path.join(state.config["cwd"], ".git")):
        run_cmd("git init")
    
    auth_url = clone_url.replace("https://", f"https://oauth2:{token}@")
    
    run_cmd("git remote remove origin")
    run_cmd(f"git remote add origin {auth_url}")
    run_cmd("git add .")
    run_cmd('git commit -m "Initial commit"')
    run_cmd("git branch -M main")
    res = run_cmd("git push -u origin main")
    
    if res["code"] != 0:
        return {"success": False, "error": f"Push Failed: {res['err']}"}
        
    return {"success": True}


def parse_actions(text):
    """Extracts actions from text without executing them."""
    actions = []
    
    # Write File
    for m in re.finditer(r'<write_file path="(.*?)">\s*(.*?)\s*</write_file>', text, re.DOTALL):
        p, c = m.groups()
        actions.append({
            "type": "write",
            "path": p.replace("./", ""),
            "content": c,
            "original": None
        })

    # Edit File
    for m in re.finditer(r'<edit_file path="(.*?)">\s*<original>(.*?)</original>\s*<replacement>(.*?)</replacement>\s*</edit_file>', text, re.DOTALL):
        p, o, r = m.groups()
        actions.append({
            "type": "edit",
            "path": p.replace("./", ""),
            "original": o,
            "replacement": r
        })
    
    # Delete File
    for m in re.finditer(r'<delete_file path="(.*?)"\s*/>', text):
        p = m.group(1)
        actions.append({
            "type": "delete",
            "path": p.replace("./", ""),
            "content": None,
            "original": None
        })

    # Terminal Commands
    for m in re.finditer(r'<run_terminal(?:\s+name="([^"]+)")?>\s*(.*?)\s*</run_terminal>', text, re.DOTALL):
        target_name = m.group(1)
        cmd = m.group(2).strip()
        actions.append({
            "type": "terminal",
            "cmd": cmd,
            "target": target_name
        })

    return actions

def apply_actions(actions, iter_name="update"):
    """Executes a list of actions."""
    logs = []
    suggested_cmds = []
    
    # Create Backup
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_iter = "".join([c for c in iter_name if c.isalnum() or c in ('-','_')])
    bk_dir = state.get_backup_path()
    bk_path = os.path.join(bk_dir, f"{ts}_{safe_iter}")
    
    try:
        def copy_ignore(src, names):
            return [n for n in names if n in state.config["exclude_patterns"]]
        shutil.copytree(state.config["cwd"], bk_path, ignore=copy_ignore, dirs_exist_ok=True)
        logs.append(f"📦 Backup: {ts}_{safe_iter}")
    except Exception as e: logs.append(f"⚠️ Backup Warning: {e}")

    for act in actions:
        try:
            if act["type"] in ["write", "edit", "delete"]:
                path = act["path"]
                clean_p = path.replace("./", "")
                fp = validate_path(clean_p)
                
                if act["type"] == "write":
                    os.makedirs(os.path.dirname(fp), exist_ok=True)
                    with open(fp, "w", encoding="utf-8") as f: f.write(act["content"])
                    logs.append(f"✅ Write: {clean_p}")

                elif act["type"] == "edit":
                    if os.path.exists(fp):
                        with open(fp, "r", encoding="utf-8") as f: content = f.read()
                        o = act["original"]
                        r = act["replacement"]
                        # Try exact stripped match first, then exact
                        if o.strip() in content:
                            content = content.replace(o.strip(), r.strip())
                            with open(fp, "w", encoding="utf-8") as f: f.write(content)
                            logs.append(f"✏️ Edited: {clean_p}")
                        elif o in content:
                            content = content.replace(o, r)
                            with open(fp, "w", encoding="utf-8") as f: f.write(content)
                            logs.append(f"✏️ Edited (Exact): {clean_p}")
                        else:
                            logs.append(f"⚠️ Search failed in: {clean_p}")
                    else:
                        logs.append(f"❌ File missing: {clean_p}")

                elif act["type"] == "delete":
                    if os.path.exists(fp):
                        os.remove(fp)
                        logs.append(f"🗑️ Deleted: {clean_p}")
                    else:
                        logs.append(f"⚠️ File not found to delete: {clean_p}")

            elif act["type"] == "terminal":
                suggested_cmds.append({"cmd": act["cmd"], "target": act["target"]})
                logs.append(f"📋 Command Extracted: {act['cmd']}")

        except Exception as e:
            logs.append(f"❌ Error applying {act['type']} on {act.get('path', '?')}: {e}")

    return {"logs": logs, "success": True, "suggested_commands": suggested_cmds}

def _process_actions_sync(text, dry_run=False, actions_override=None):
    try:
        # If actions are provided directly (from approval flow), use them
        if actions_override is not None:
             # Calculate iteration name if possible, or default
             return apply_actions(actions_override)

        # Otherwise parse from text
        actions = parse_actions(text)
        
        if dry_run:
            # Populate original content for write actions checks
            for act in actions:
                if act["type"] == "write":
                     try:
                         fp = validate_path(act["path"].replace("./", ""))
                         if os.path.exists(fp):
                             with open(fp, "r", encoding="utf-8") as f:
                                 act["original"] = f.read()
                     except: pass
            
            # Return full objects for UI Diff
            return {
                "logs": ["🔍 Dry Run: Parsed Actions"], 
                "success": True, 
                "pending_changes": [a for a in actions if a["type"] != "terminal"],
                "suggested_commands": [{"cmd": a["cmd"], "target": a["target"]} for a in actions if a["type"] == "terminal"]
            }
        
        # Immediate execution logic (Legacy/Normal mode)
        iter_match = re.search(r'<iteration_name>(.*?)</iteration_name>', text)
        iter_name = iter_match.group(1).strip() if iter_match else "update"
        return apply_actions(actions, iter_name)

    except Exception as e:
        traceback.print_exc()
        return {"logs": [f"❌ Processing Error: {str(e)}"], "success": False, "suggested_commands": [], "pending_changes": []}

@app.post("/api/execute")
async def execute_ai_actions(req: Request):
    try:
        data = await req.json()
        text = data.get("text", "")
        dry_run = data.get("dry_run", False)
        actions = data.get("actions", None) # Optional direct execution list
        
        return await asyncio.to_thread(_process_actions_sync, text, dry_run, actions)
    except Exception as e:
        traceback.print_exc()
        return {"logs": [f"❌ Critical Server Error: {str(e)}"], "success": False, "pending_changes": []}


@app.post("/api/terminals")
def create_terminal_endpoint(req: Request):
    tid = term.create_terminal()
    return {"id": tid}

@app.get("/api/terminals")
def list_terminals_endpoint():
    return term.list_terminals()

@app.delete("/api/terminals/{term_id}")
def delete_terminal_endpoint(term_id: str):
    return {"success": term.kill_terminal(term_id)}

@app.websocket("/ws/terminal/{term_id}")
async def terminal_websocket(websocket: WebSocket, term_id: str):
    await websocket.accept()
    
    history = term.get_history(term_id)
    for line in history:
        await websocket.send_text(line)

    async def send_output():
        while True:
            try:
                lines = term.get_output(term_id)
                for line in lines:
                    await websocket.send_text(line)
                await asyncio.sleep(0.05)
            except: break
    task = asyncio.create_task(send_output())
    try:
        while True:
            data = await websocket.receive_text()
            term.write(term_id, data)
    except WebSocketDisconnect:
        task.cancel()

# --- Backup Endpoints ---
@app.get("/api/backups")
def list_backups():
    bk_dir = state.get_backup_path()
    if not os.path.exists(bk_dir): return []
    try:
        return sorted([
            {"name": n, "time": os.path.getctime(os.path.join(bk_dir, n))}
            for n in os.listdir(bk_dir) 
            if os.path.isdir(os.path.join(bk_dir, n))
        ], key=lambda x: x["time"], reverse=True)
    except: return []

@app.delete("/api/backups/{name}")
def delete_backup(name: str):
    bk_dir = state.get_backup_path()
    target = os.path.join(bk_dir, name)
    if os.path.commonpath([target, bk_dir]) == bk_dir and os.path.exists(target):
         try:
             shutil.rmtree(target)
             return {"success": True}
         except Exception as e: return {"success": False, "error": str(e)}
    return {"success": False, "error": "Invalid path"}

@app.post("/api/backups/rename")
async def rename_backup(req: Request):
    data = await req.json()
    old_name = data.get("oldName")
    new_name = data.get("newName")
    
    if not old_name or not new_name: return {"success": False, "error": "Missing names"}
    
    # Validation
    if "/" in new_name or "\\" in new_name: return {"success": False, "error": "Invalid name"}
    
    bk_dir = state.get_backup_path()
    src = os.path.join(bk_dir, old_name)
    dst = os.path.join(bk_dir, new_name)
    
    if os.path.exists(src) and not os.path.exists(dst):
        try:
            os.rename(src, dst)
            return {"success": True}
        except Exception as e: return {"success": False, "error": str(e)}
    
    return {"success": False, "error": "Invalid operation"}


@app.post("/api/backups/restore")
async def restore(req: Request):
    data = await req.json()
    bk_name = data.get("name")
    if not bk_name or "/" in bk_name or "\\" in bk_name:
        return {"success": False, "error": "Invalid backup name"}
        
    bk_dir = state.get_backup_path()
    src = os.path.join(bk_dir, bk_name)
    if os.path.exists(src):
        try:
            for item in os.listdir(state.config["cwd"]):
                if item == ".ai_backups" or item == ".git": continue
                p = os.path.join(state.config["cwd"], item)
                if os.path.isfile(p): os.unlink(p)
                elif os.path.isdir(p): shutil.rmtree(p)
            
            shutil.copytree(src, state.config["cwd"], dirs_exist_ok=True)
            return {"success": True}
        except Exception as e: return {"success": False, "error": str(e)}
    return {"success": False}

@app.post("/api/config")
async def update_config(req: Request):
    data = await req.json()
    state.config.update(data)
    state.save_config()
    return state.config

if __name__ == "__main__":
    threading.Thread(target=check_updates, daemon=True).start()
    t = threading.Thread(target=lambda: uvicorn.run(app, host="127.0.0.1", port=4141, log_level="critical"), daemon=True)
    t.start()
    webview.create_window('Tejas GPT II', 'http://127.0.0.1:4141', width=1400, height=950, background_color='#09090b')
    webview.start()