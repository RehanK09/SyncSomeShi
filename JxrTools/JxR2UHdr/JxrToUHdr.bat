@echo off
mkdir UltraHDR_Output
for %%f in (*.jxr) do (
    echo Making GoPro-style HDR: "%%f"...
    jxr2uhdr.exe -i "%%f" -o "UltraHDR_Output\%%~nf.jpg" -q 95
)
pause
