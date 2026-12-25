@echo off
for %%f in (*.jxr) do (
    echo Converting "%%f"...
    jxr_to_avif.exe "%%f" "%%~nf.avif"
)
pause
