## For Desktop Application


pip install pyinstaller
pyinstaller --noconsole --name VidStudio --collect-all imageio_ffmpeg --hidden-import shorts_studio vidstudio.py

(keep vidstudio.py and shorts_studio.py in the same folder)
