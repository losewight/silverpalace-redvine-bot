# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_dynamic_libs

datas = [('templates', 'templates'), ('win_ocr_daemon.ps1', '.')]
binaries = []
hiddenimports = [
    'onnxruntime.capi._pybind_state',
    'onnxruntime.capi.onnxruntime_pybind11_state',
]
tmp_ret = collect_all('onnxocr')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
binaries += collect_dynamic_libs('onnxruntime')


def _keep_entry(entry, drop_markers):
    norm = entry[0].replace('\\', '/').lower()
    return not any(m in norm for m in drop_markers)


_DROP_BINARIES = (
    'opencv_videoio_ffmpeg',
    'pil/_avif',
    'cryptography/',
)
_DROP_DATAS = (
    'cryptography/',
    'onnxruntime/transformers/',
    'onnxruntime/quantization/',
    'onnxruntime/tools/',
    'onnxruntime/datasets/',
    'onnxruntime/thirdpartynotices.txt',
)


a = Analysis(
    ['controller.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'pytest',
        'matplotlib',
        'tkinter',
        'cryptography',
        'OpenSSL',
        'onnxruntime.transformers',
        'onnxruntime.quantization',
        'onnxruntime.tools',
        'onnxruntime.datasets',
        'onnxocr.ocr_images_pdfs',
    ],
    noarchive=False,
    optimize=0,
)
a.binaries = [x for x in a.binaries if _keep_entry(x, _DROP_BINARIES)]
a.datas = [x for x in a.datas if _keep_entry(x, _DROP_DATAS)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='redvine_auto',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='redvine_auto',
)
