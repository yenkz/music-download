import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
import wave

from mutagen.id3 import TIT2, TPE1
from mutagen.wave import WAVE


class DownloadRenamerTests(unittest.TestCase):
    def test_completion_renames_from_tags_and_records_the_collision_suffix(self):
        script = Path(__file__).resolve().parents[1] / 'scripts/rename_completed_downloads.py'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / 'downloads'
            downloads.mkdir()
            queue = root / 'events/pending'
            queue.mkdir(parents=True)

            source = downloads / 'original.wav'
            with wave.open(str(source), 'wb') as audio:
                audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                audio.writeframes(b'\x00' * 16)
            tagged = WAVE(source)
            tagged.add_tags()
            tagged.tags.add(TPE1(encoding=3, text=['BeyoncÃ©']))
            tagged.tags.add(TIT2(encoding=3, text=['Song &amp; Dance (Club Edit)']))
            tagged.save()
            contents = source.read_bytes()
            occupied = downloads / 'Beyoncé - Song & Dance (Club Edit).wav'
            occupied.write_bytes(b'existing file')

            transfer_id = str(uuid.uuid4())
            entry = queue / f'{uuid.uuid4()}.json'
            event = {'type': 'DownloadFileComplete', 'localFilename': '/downloads/original.wav',
                     'transfer': {'id': transfer_id, 'size': len(contents)}}
            entry.write_text(json.dumps(event), encoding='utf-8')
            command = [sys.executable, str(script), str(downloads), str(queue)]
            subprocess.run(command, cwd=root, check=True, capture_output=True)

            self.assertFalse(source.exists())
            self.assertEqual(occupied.read_bytes(), b'existing file')
            receipt = queue.parent / 'handled' / f'{transfer_id}.json'
            final_name = json.loads(receipt.read_text(encoding='utf-8'))['localFile']['path']
            self.assertEqual(final_name, 'Beyoncé - Song & Dance (Club Edit) [2].wav')
            self.assertEqual((downloads / final_name).read_bytes(), contents)

            entry.write_text(json.dumps(event), encoding='utf-8')
            subprocess.run(command, cwd=root, check=True, capture_output=True)
            self.assertFalse(entry.exists())
            self.assertEqual((downloads / final_name).read_bytes(), contents)
