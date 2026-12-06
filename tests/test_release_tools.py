import importlib.util
import json
import os
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package = load("package")


def make_tree(root, version="0.3.1"):
    files = {
        "plugin.json": json.dumps({"name": "Mudfish VPN"}),
        "package.json": json.dumps({"name": "mudfish-decky", "version": version}),
        "main.py": "print('x')",
        "README.md": "# readme",
        "dist/index.js": "js",
        "dist/index.js.map": "source map: debugging only, not shipped",
        "py_modules/mudfish_decky/__init__.py": "",
        "py_modules/mudfish_decky/nodes.py": "x = 1",
        "py_modules/mudfish_decky/__pycache__/nodes.cpython-314.pyc": "junk",
        "tests/test_x.py": "not shipped",
        "src/index.tsx": "not shipped",
    }
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, "src")
        os.makedirs(self.src)
        make_tree(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def test_version_from_package_json(self):
        self.assertEqual(package.read_version(self.src), "0.3.1")

    def test_zip_has_decky_layout_and_only_runtime_files(self):
        out = package.build_zip(self.src, os.path.join(self.tmp.name, "out"))
        self.assertEqual(os.path.basename(out), "mudfish-decky-0.3.1.zip")
        with zipfile.ZipFile(out) as z:
            names = sorted(z.namelist())
        self.assertEqual(names, [
            "mudfish-decky/README.md",
            "mudfish-decky/dist/index.js",
            "mudfish-decky/main.py",
            "mudfish-decky/package.json",
            "mudfish-decky/plugin.json",
            "mudfish-decky/py_modules/mudfish_decky/__init__.py",
            "mudfish-decky/py_modules/mudfish_decky/nodes.py",
        ])

    def test_missing_build_output_fails(self):
        os.remove(os.path.join(self.src, "dist", "index.js"))
        with self.assertRaises(SystemExit):
            package.build_zip(self.src, os.path.join(self.tmp.name, "out"))


if __name__ == "__main__":
    unittest.main()
