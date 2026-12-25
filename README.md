# Antigravity Studio

A private, self-hosted web workspace for working on coding projects with **Gemma 4 12B** (`gemma4:12b-mlx` on MacBook Air, `gemma4:12b` on Windows 11) powered by the **Google Antigravity Python SDK** (`google-antigravity`), designed to work seamlessly across **Windows 11, macOS, and your Pixel phone**.

## Key Features

- **Google Antigravity SDK Runtime**: Uses `LocalOpenAIAgentConfig(...).lightweight()` (for Ollama, `mlx_lm.server`, or LM Studio) and `LiteRTAgentConfig` (for `.litertlm` checkpoints), with workspace containment (`policy.workspace_only`) and streaming `response`, `response.thoughts`, and `response.tool_calls`.
- **Interactive Command Approvals**: When the agent wants to run a shell command (`run_command`), you can tap **Approve** or **Deny** right from your desktop browser or Pixel phone (or toggle auto-approve in Settings).
- **3-Pane Desktop + Mobile PWA**:
  - **Windows 11 & MacBook Air**: Projects & Sessions sidebar, streaming Agent Chat canvas, and a collapsible File Explorer / Inline Editor / Git Diff inspector.
  - **Pixel Phone**: Responsive mobile layout with bottom navigation (**Chat / Files / Projects / Settings**) and PWA manifest so you can **Add to Home screen** in Chrome.
- **Persistent Multi-Device Sync**: Projects, sessions, thoughts, tool calls, and token usage are saved in SQLite (`~/.antigravity-studio/studio.db`) and streamed live over WebSockets to all connected devices.
- **Private LAN Security**: Optional numeric PIN lock in **Models & Settings** so only you can access your workspace over Wi-Fi or Tailscale.

---

## Quick Start

### 1. MacBook Air (`gemma4:12b-mlx`)

1. Start your local MLX-backed server (pick whichever you prefer):
   - **Ollama**: `ollama pull gemma4:12b-mlx` (Ollama runs on `http://localhost:11434/v1`)
   - **mlx-lm**: `pip install mlx-lm && mlx_lm.server --model mlx-community/gemma-4-12b-it-4bit --port 8080`
   - **LM Studio**: Load your MLX Gemma 4 12B model and enable the local server (`http://localhost:1234/v1`)
2. Launch Antigravity Studio:
   ```bash
   chmod +x start.sh
   ./start.sh
   ```
3. Open `http://localhost:8765` on your MacBook Air, or the printed **LAN URL** (e.g. `http://192.168.1.42:8765`) on your **Windows 11 PC** or **Pixel phone**.

### 2. Windows 11 PC (`gemma4:12b`)

1. Pull and run Gemma 4 12B in Ollama (or start LM Studio's local server):
   ```powershell
   ollama pull gemma4:12b
   ```
2. Double-click `start.bat` or run in PowerShell:
   ```powershell
   .\start.ps1
   ```
3. If Windows Defender Firewall prompts on first launch, allow access on **Private networks** so your Pixel phone and MacBook Air can connect.

### 3. Pixel Phone (PWA + Remote Access)

1. Open **Connect Pixel / Devices** in the sidebar to copy your host machine's LAN URL (e.g. `http://192.168.1.42:8765`).
2. Open that URL in Chrome on your Pixel phone.
3. Tap the browser menu (**⋮**) → **Add to Home screen** to install it as a standalone app.
4. *(Optional)* To use your MacBook Air or Windows 11 workspace when away from home Wi-Fi, install [Tailscale](https://tailscale.com) (free personal plan) on your devices and open `http://<tailscale-ip>:8765` with a **Private Access PIN** enabled in Settings.
