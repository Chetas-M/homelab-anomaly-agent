@echo off
echo Starting Alpha Edge Collector...
cd /d "%~dp0"
python -m collector.agent
