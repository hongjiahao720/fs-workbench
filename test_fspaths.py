"""目录选择、首次演示与正式词库保护的隔离测试。"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import fspaths


class PathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.demo = Path(__file__).resolve().parent/'demo'
        self.legacy = self.root/'legacy'/'20-命名'
        for override in (patch.dict(os.environ, FS_KB_ROOT='', FS_NAMER_HOME=''),
                         patch.object(fspaths, 'base_dir', return_value=str(self.root)),
                         patch.object(fspaths, 'bundle_dir', return_value=str(self.demo)),
                         patch.object(fspaths, 'KB_DIR', str(self.legacy))):
            override.start()
            self.addCleanup(override.stop)

    def test_demo(self):
        folder = Path(fspaths.ensure())
        self.assertEqual(folder, self.root/'data')
        self.assertTrue(fspaths.is_demo(folder))
        self.assertEqual(fspaths.knowledge_root(), folder)
        (folder/fspaths.SEEDS[1]).unlink()
        with self.assertRaises(FileNotFoundError):
            fspaths.ensure()
        self.assertFalse((folder/fspaths.SEEDS[1]).exists())

    def test_missing_explicit_dictionary(self):
        os.environ['FS_NAMER_HOME'] = str(self.root/'empty')
        with self.assertRaises(FileNotFoundError):
            fspaths.ensure()
        self.assertFalse((self.root/'empty').exists())

    def test_explicit_root(self):
        os.environ['FS_KB_ROOT'] = str(self.root)
        with self.assertRaises(FileNotFoundError):
            fspaths.ensure()
        folder = self.root/'20-命名'
        shutil.copytree(self.demo,folder)
        self.assertEqual(Path(fspaths.ensure()),folder)
        custom = self.root/'other'
        shutil.copytree(self.demo,custom)
        os.environ['FS_NAMER_HOME'] = str(custom)
        self.assertEqual(Path(fspaths.ensure()),custom)
        self.assertEqual(fspaths.knowledge_root(),self.root)

    def test_dictionary_only(self):
        folder = self.root/'20-命名'
        shutil.copytree(self.demo,folder)
        os.environ['FS_NAMER_HOME'] = str(folder)
        self.assertEqual(fspaths.knowledge_root(),folder)
        (self.root/'INDEX.md').write_text('# 示例','utf8')
        self.assertEqual(fspaths.knowledge_root(),self.root)
        os.environ['FS_KB_ROOT'] = str(self.root/'missing')
        with self.assertRaises(FileNotFoundError):
            fspaths.knowledge_root()

    def test_legacy(self):
        shutil.copytree(self.demo,self.legacy)
        self.assertEqual(Path(fspaths.ensure()),self.legacy)
        self.assertEqual(fspaths.knowledge_root(),self.legacy.parent)

    def test_beside_does_not_mix_legacy(self):
        shutil.copytree(self.demo,self.legacy)
        folder = self.root/'data'
        shutil.copytree(self.demo,folder)
        self.assertEqual(Path(fspaths.ensure()),folder)
        self.assertEqual(fspaths.knowledge_root(),folder)

    def test_partial_local_data(self):
        folder = self.root/'data'
        folder.mkdir()
        source = folder/fspaths.SEEDS[2]
        source.write_text('custom','utf8')
        with self.assertRaises(FileNotFoundError):
            fspaths.ensure()
        self.assertEqual(list(folder.iterdir()),[source])
        self.assertEqual(source.read_text('utf8'),'custom')


if __name__ == '__main__':
    unittest.main()
