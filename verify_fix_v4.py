import os
from urllib.parse import unquote
from pathlib import Path

# Mocking the environment
THUMB_DIR = "/tmp/fake_thumb_dir"
os.makedirs(THUMB_DIR, exist_ok=True)

def _thumb_path_for(filename):
    if not filename:
        return None
    stem = os.path.splitext(filename)[0]
    path = os.path.join(THUMB_DIR, stem + ".jpg")
    print(f"  _thumb_path_for checking: {path}")
    return path if os.path.isfile(path) else None

def test_logic(path_str):
    filename = unquote(path_str[len("/thumb/"):])
    if os.path.isabs(filename) or filename in (".", ".."):
        return "400"
    
    base_name = os.path.basename(filename)
    path = os.path.join(THUMB_DIR, base_name + ".jpg")
    print(f"  test_logic path: {path}")
    if os.path.commonpath([os.path.abspath(THUMB_DIR), os.path.abspath(path)]) != os.path.abspath(THUMB_DIR):
        return "404"
    
    return _thumb_path_for(filename)

# Mock a file
with open(os.path.join(THUMB_DIR, "real_thumb.jpg"), "w") as f:
    f.write("data")

print(f"Test ../../../etc/hosts.jpg: {test_logic('../../../etc/hosts.jpg')}")
print(f"Test real_thumb.jpg: {test_logic('real_thumb.jpg')}")
