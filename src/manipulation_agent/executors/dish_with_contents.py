"""Native rigid dish carrying an additional textured mesh on its base link."""
from pathlib import Path
import tempfile

import omnigibson as og
from omnigibson.objects.dataset_object import DatasetObject
from omnigibson.utils.asset_utils import decrypted, get_dataset_path

from .food_mesh import compose_food_mesh, verified_food_asset


class DishWithContents(DatasetObject):
    def _prepare_to_load(self):
        # The native loader produces a private prepared layer with model scale,
        # material paths, articulation and collision geometry already resolved.
        dish_path = super()._prepare_to_load()
        recipe = self._load_config['visual_contents']
        food = verified_food_asset(Path(get_dataset_path('behavior-1k-assets')), recipe)
        from omnigibson import lazy

        with decrypted(str(food)) as source:
            dish = lazy.pxr.Usd.Stage.Open(dish_path)
            portion = lazy.pxr.Usd.Stage.Open(source)
            compose_food_mesh(dish, portion, food, recipe, lazy.pxr)
            # Write only inside OmniGibson's per-session temporary directory.
            output = Path(tempfile.mkdtemp(prefix='filled_dish_', dir=og.tempdir)) / 'dish.usdc'
            if not dish.GetRootLayer().Export(str(output)):
                raise RuntimeError('Could not export the filled dish')
        return str(output)
