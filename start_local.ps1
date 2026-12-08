$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:UV_UNMANAGED_INSTALL = Join-Path $PSScriptRoot '.local-tools\uv'
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PSScriptRoot '.local-tools\python'
$uv = Join-Path $env:UV_UNMANAGED_INSTALL 'uv.exe'

try {
    if (-not (Test-Path -LiteralPath $uv)) {
        Write-Host 'Downloading the private runtime manager (no Python installation needed)...'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $installer = Join-Path ([IO.Path]::GetTempPath()) (([Guid]::NewGuid().ToString()) + '.ps1')
        try {
            Invoke-WebRequest -UseBasicParsing -Uri 'https://astral.sh/uv/0.13.13/install.ps1' -OutFile $installer
            & $installer
            if (-not (Test-Path -LiteralPath $uv)) {
                throw 'The private runtime manager could not be installed.'
            }
        } finally {
            Remove-Item -LiteralPath $installer -ErrorAction SilentlyContinue
        }
    }
    Write-Host 'Preparing private Python and packages. First launch may take a few minutes...'
    & $uv run --no-project --managed-python --python 3.11 --with-requirements requirements.txt python run_local.py
    if ($LASTEXITCODE -ne 0) {
        throw "The launcher stopped with exit code $LASTEXITCODE. Review the error above."
    }
} catch {
    Write-Host $_.Exception.Message
    Read-Host 'Press Enter to close'
    exit 1
}
exit 0
