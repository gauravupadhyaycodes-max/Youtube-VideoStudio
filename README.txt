VidStudio - setup on Windows 11 + VS Code
=========================================
1. Install Python 3.10+ from python.org (tick "Add python.exe to PATH").
2. Open this folder in VS Code  ->  Terminal > New Terminal:
       python -m venv venv
       venv\Scripts\activate
       pip install -r requirements.txt
       python vidstudio.py
(FFmpeg is bundled through imageio-ffmpeg - nothing else to install.)
Press Ctrl+Shift+P > "Python: Select Interpreter" > pick the venv one.
