@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   Twin v6 · Windows 一键环境初始化 (venv + 依赖 + BGE 向量库)
echo ============================================================
if not exist ".venv\Scripts\python.exe" (
    echo [1/4] 创建 Python 虚拟环境 .venv ...
    python -m venv .venv
    if errorlevel 1 (
        echo 请先安装 Python 3.11+ 并勾选 Add Python to PATH！
        pause
        exit /b 1
    )
)
echo [2/4] 安装核心依赖 ...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt
echo [3/4] 初始化 .env 模板 ...
if not exist ".env" copy ".env.example" ".env" >nul
echo [4/4] 下载本地 512d BGE 中文书籍向量模型 (~95MB，纯 NumPy 无需显卡) ...
".venv\Scripts\python.exe" scripts\download_bge.py
echo.
echo ✅ 初始化完成！双击 start.bat 即可启动独立桌面控制台。
pause
