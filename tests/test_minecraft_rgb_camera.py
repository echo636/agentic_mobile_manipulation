"""Regression cases for the Minecraft adapter's RGB-to-target boundary."""
import base64
from pathlib import Path
import sys
import tempfile
import unittest

try:
    import numpy as np
    from PIL import Image
except ImportError:
    raise unittest.SkipTest("Minecraft camera tests require numpy and Pillow")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/minecraft"))
from rgb_camera import H, W, gui, pick_pixel, scene


class CameraBoundaryTest(unittest.TestCase):
    def test_foreground_owns_the_pixel(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            (root/'blocks').mkdir()
            Image.new('RGB',(16,16),(200,100,60)).save(root/'blocks/stone.png')
            blocks=np.zeros((13,8,15),np.uint8)
            blocks[6,3,8]=1
            blocks[6,3,9]=1
            obs=dict(shape=list(blocks.shape),origin=[0,0,0],eye=[6.5,3.5,5.5],
                     voxels=base64.b64encode(blocks.tobytes()).decode(),palette=['air','stone'])
            image,depth=scene(obs,root,None)
            # Center of the horizon in the South camera, bottom-right panel.
            x,y=W+W//2,H+round(H/2-W/2*np.tan(np.deg2rad(24))/np.tan(np.deg2rad(48)))
            self.assertEqual([6,3,8],pick_pixel(depth,[x/image.width,y/image.height]).tolist())
            self.assertFalse(np.any(np.all(depth==[6,3,9],axis=-1)))
            self.assertEqual(-32768,int(pick_pixel(depth,[.01,.01])[0]))

    def test_gui_hit_and_invalid_coordinates(self):
        with tempfile.TemporaryDirectory() as folder:
            img,slots=gui(dict(start=27,slots=[None]*63,cursor=None),folder)
            self.assertEqual(0,pick_pixel(slots,[65/img.width,55/img.height]))
            self.assertEqual(27,pick_pixel(slots,[65/img.width,365/img.height]))
            self.assertEqual(-1,pick_pixel(slots,[0,0]))
            for uv in ([1.1,0],[-1,0],[float('nan'),0],[0],['1',0]):
                with self.assertRaises(ValueError): pick_pixel(slots,uv)


if __name__=="__main__":
    unittest.main()
