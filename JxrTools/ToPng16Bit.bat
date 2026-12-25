@echo off
for %%f in (*.jxr) do (
    echo Converting "%%f" to 16-bit PNG...
    jxr_to_png.exe "%%f" "%%~nf.png"
)
pause
