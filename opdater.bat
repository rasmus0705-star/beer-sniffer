@echo off
chcp 65001 > nul
set PYTHONUTF8=1
cd /d C:\Kodning\beer-sniffer
echo.
echo ============================================================
echo            BeerSniffer - Daglig Opdatering
echo ============================================================
echo.
REM Aktiver virtual environment
call .venv\Scripts\activate.bat
if errorlevel 1 (
    echo FEJL: Kunne ikke aktivere virtual environment
    pause
    exit /b 1
)
REM ---- Hent GitHub foer scraping, saa push ikke fejler pga. en gammel kopi ----
echo [0/5] Synkroniserer med GitHub foer scraping...
git fetch origin
if errorlevel 1 goto :git_sync_error
git merge-base --is-ancestor origin/master HEAD
if errorlevel 1 (
    git merge --ff-only origin/master
    if errorlevel 1 goto :git_sync_error
)
echo    OK - lokal master er up-to-date.
echo.
REM ---- Tjek om fejlliste.xlsx er laast (Excel aaben) ----
echo [0/4] Tjekker om fejlliste.xlsx er aaben i Excel...
python -c "open('fejlliste.xlsx','a').close()" 2>nul
if errorlevel 1 (
    echo.
    echo ============================================================
    echo  STOP: fejlliste.xlsx ser ud til at vaere aaben i Excel.
    echo  Luk filen i Excel og koer denne bat igen.
    echo ============================================================
    echo.
    pause
    exit /b 1
)
echo    OK - filen er ikke laast.
echo.
REM ---- Koer build_data.py (scraper + facit + data.json) ----
echo [1/4] Scraper alle butikker, anvender facit og bygger data.json...
echo.
if not exist logs mkdir logs
python -u build_data.py > logs\seneste_scrape.log 2>&1
set BUILD_EXIT=%errorlevel%
type logs\seneste_scrape.log
if not "%BUILD_EXIT%"=="0" (
    echo.
    echo FEJL: build_data.py fejlede
    pause
    exit /b 1
)
REM ---- Stage alle build-outputs ----
REM data.json      = selve prisdata
REM fejlliste.xlsx = facitliste
REM index.html     = DATA_VERSION cache-stempel (opdateres hvert build)
REM ol/            = individuelle oel-sider med dagens priser
REM sitemap.xml    = regenereres hvert build
echo.
echo [2/4] Tilfoejer build-outputs til git...
git add data.json price_history.json fejlliste.xlsx index.html ol/ bryggeri/ sitemap.xml opdater.bat
git add -A bryggeri/
REM ---- Commit (kun hvis der er aendringer) ----
echo.
echo [3/4] Committer...
git diff --cached --quiet
if errorlevel 1 (
    git commit -m "Daglig opdatering %date%"
) else (
    echo    Ingen aendringer at committe - springer commit og push over.
    goto :done
)
if errorlevel 1 (
    echo.
    echo FEJL: Git commit fejlede
    pause
    exit /b 1
)
REM ---- Push ----
echo.
echo [4/4] Pusher til GitHub...
git push
if errorlevel 1 (
    echo.
    echo FEJL: Git push fejlede
    pause
    exit /b 1
)
:done
echo.
echo ============================================================
echo  FAERDIG! beersniffer.dk opdateres om 1-2 minutter.
echo ============================================================
echo.
pause
goto :eof

:git_sync_error
echo.
echo ============================================================
echo  STOP: GitHub har aendringer, som ikke kan flettes automatisk.
echo  Scrapingen er ikke startet. Synkroniser master og proev igen.
echo ============================================================
echo.
pause
exit /b 1
