import os
from urllib.parse import unquote
from pathlib import Path

# Mocking the variables
THUMB_DIR = "/tmp/fake_thumb_dir"
os.makedirs(THUMB_DIR, exist_ok=True)

def test_logic(path_str):
    filename = unquote(path_str[len("/thumb/"):])
    if os.path.isabs(filename) or filename in (".", ".."):
        return "400"
    
    base_name = os.path.basename(filename)
    path = os.path.join(THUMB_DIR, base_name + ".jpg")
    
    if os.path.commonpath([os.path.abspath(THUMB_DIR), os.path.abspath(path)]) != os.path.abspath(THUMB_DIR):
        return "404"
    return "200"

print(f"Test ../../../etc/hosts.jpg: {test_logic('../../../etc/hosts.jpg')}")
print(f"Test screenshot-1.jpg: {test_logic('screenshot-1.jpg')}")
