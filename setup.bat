@echo off
REM One-time setup on Windows. Run from the kitebot folder.
python -m venv .venv || goto :error
call .venv\Scripts\activate
pip install -r requirements.txt || goto :error
if not exist .env copy .env.example .env
python -m pytest -q || goto :error
python -m kitebot universe --refresh
echo.
echo Setup done. Edit .env if you want to add your ANTHROPIC_API_KEY (never share it).
pause
exit /b 0
:error
echo Setup FAILED - read the error above, or open an issue on GitHub (never share your .env).
pause
exit /b 1
