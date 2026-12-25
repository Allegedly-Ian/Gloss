"""Build the x64 Windows portable ZIP with Python 3.11+ and the .NET SDK (8+)."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import subprocess
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile, ZIP_DEFLATED


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PYTHON = 'https://www.python.org/ftp/python/3.14.11/python-3.14.11-embed-amd64.zip'
NUGET = 'https://api.nuget.org/v3-flatcontainer/'
WEBVIEW = 'microsoft.web.webview2'
FRAMEWORK = 'microsoft.netframework.referenceassemblies.net48'


def download(url, digest):
    with urlopen(url, timeout=60) as response:
        data = response.read()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f'Checksum mismatch: {url}')
    return ZipFile(BytesIO(data))


def package(name, version, digest):
    return download(f'{NUGET}{name}/{version}/{name}.{version}.nupkg', digest)


def compile_host(folder):
    # Use Roslyn directly with just the Framework assemblies needed for WinForms.
    # No restore, machine-specific NuGet feed or Windows targeting pack needed.
    version = subprocess.check_output(['dotnet', '--version'], text=True).strip()
    sdks = subprocess.check_output(['dotnet', '--list-sdks'], text=True).splitlines()
    base = next(line.split('[', 1)[1].rstrip(']') for line in sdks if line.startswith(version + ' '))
    compiler = Path(base) / version / 'Roslyn' / 'bincore' / 'csc.dll'
    with package(FRAMEWORK, '1.0.3', '8a7e348538e7eb91351696911689f49e3d4f63f8bab517432bbe159b8b1104a2') as refs:
        for name in ('mscorlib', 'System', 'System.Core', 'System.Drawing', 'System.Windows.Forms'):
            (folder / f'{name}.dll').write_bytes(refs.read(f'build/.NETFramework/v4.8/{name}.dll'))
    with package(WEBVIEW, '1.0.4443.33', 'a570cb0767db31c525040c4f889aa32cedbd71ff92d5fc2e0e98b85f9530d44b') as sdk:
        for name in ('Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll'):
            (folder / name).write_bytes(sdk.read('lib/net462/' + name))
        references = ['-r:' + f.name for f in sorted(folder.glob('*.dll'))]
        (folder / 'WebView2Loader.dll').write_bytes(sdk.read('runtimes/win-x64/native/WebView2Loader.dll'))
        for name in ('LICENSE.txt', 'NOTICE.txt'):
            (folder / ('WebView2-' + name)).write_bytes(sdk.read(name))
    subprocess.run(['dotnet', str(compiler), '-nologo', '-noconfig', '-nostdlib+', '-deterministic',
                    '-target:winexe', '-platform:x64', '-optimize+', '-out:Gloss.exe',
                    '-win32icon:' + str(HERE / 'Gloss.ico'), '-win32manifest:' + str(HERE / 'Gloss.manifest'),
                    *references, str(HERE / 'Gloss.cs')], cwd=folder, check=True)


def build():
    dest = ROOT / 'dist' / 'Gloss-Windows-x64.zip'
    dest.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        folder = Path(tmp)
        compile_host(folder)
        with ZipFile(folder / dest.name, 'w', compression=ZIP_DEFLATED) as out:
            for name in ('Gloss.exe', 'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll',
                         'WebView2Loader.dll', 'WebView2-LICENSE.txt', 'WebView2-NOTICE.txt'):
                out.write(folder / name, 'Gloss/' + name)
            out.write(ROOT / 'README.md', 'Gloss/README.md')
            with download(PYTHON, '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964') as runtime:
                for name in runtime.namelist():
                    out.writestr('Gloss/runtime/' + name, runtime.read(name))
            # Python's isolated ._pth contains '.', relative to the embedded interpreter.
            # Never copy a developer checkout, local papers, keys or bytecode wholesale.
            for pattern in ('*.py', 'static/index.html', 'static/js/*.js', 'static/css/*.css'):
                for source in sorted((ROOT / 'gloss').glob(pattern)):
                    out.write(source, 'Gloss/runtime/' + source.relative_to(ROOT).as_posix())
        (folder / dest.name).replace(dest)
    print(dest, sha256(dest.read_bytes()).hexdigest())


if __name__ == '__main__':
    build()
