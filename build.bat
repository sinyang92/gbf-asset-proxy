@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

:: 用法: build.bat [mitmdump.exe 的路径]
set MITMDUMP_SRC=%~1

echo [1/3] 安装打包工具...
python -m pip install --upgrade pyinstaller pystray pillow || goto :fail

echo [2/3] 打包 GUI...
python -m PyInstaller --onefile --noconsole --hidden-import pystray._win32 --name gbf-local-cache gui.py || goto :fail

echo [3/3] 整理发布目录 release\ ...
:: 不删除 release\ 目录,只覆盖程序文件,这样里面的 cache\ 和 settings.json 会保留
if not exist release mkdir release
copy /y dist\gbf-local-cache.exe release\ >nul
copy /y main.py release\ >nul
copy /y config.py release\ >nul
if not "%MITMDUMP_SRC%"=="" copy /y "%MITMDUMP_SRC%" release\mitmdump.exe >nul

if not exist release\mitmdump.exe (
  echo.
  echo 提示: release\ 里还缺 mitmdump.exe。请到 mitmproxy.org 下载 Windows 版压缩包,把其中的 mitmdump.exe 放进 release\ 。
)
echo 完成。
exit /b 0

:fail
echo 打包失败,请查看上面的报错。
exit /b 1
