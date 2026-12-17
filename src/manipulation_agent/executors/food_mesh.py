"""Attach one native, textured food mesh to a dish, without adding a physics body."""
import hashlib
import math
from pathlib import Path
import re


def configure_dish(entry, recipe):
    if entry['class_name'] != 'DatasetObject':
        raise ValueError('The serving dish must be a native dataset object')
    entry.update(class_module='manipulation_agent.executors.dish_with_contents', class_name='DishWithContents')
    entry['args'].setdefault('load_config', {})['visual_contents'] = recipe


def verified_food_asset(asset_root, recipe):
    category, model = recipe['category'], recipe['model']
    if not all(isinstance(v, str) and re.fullmatch(r'[a-z0-9_]+', v) for v in (category, model)):
        raise ValueError('Invalid food model identifier')
    for field in ('scale', 'offset'):
        values = recipe[field]
        if len(values) != 3 or not all(type(v) in (float, int) and math.isfinite(v) for v in values):
            raise ValueError('Invalid food mesh transform')
    if min(recipe['scale']) <= 0:
        raise ValueError('Food mesh scales must be positive')
    directory = Path(asset_root) / 'objects' / category / model
    asset = directory / 'usd' / (model + '.encrypted.usd')
    if hashlib.sha256(asset.read_bytes()).hexdigest() != recipe['usd_sha256']:
        raise ValueError('Food mesh differs from the pinned asset')
    materials = hashlib.sha256()
    for path in sorted((directory / 'material').iterdir()):
        if path.is_file():
            materials.update(path.name.encode() + b'\0' + hashlib.sha256(path.read_bytes()).digest())
    if materials.hexdigest() != recipe['material_sha256']:
        raise ValueError('Food materials differ from the pinned asset')
    return asset


def compose_food_mesh(dish, food, encrypted_asset, recipe, pxr):
    """Both pinned models have a single static visual mesh with one MDL material."""
    geom, shade, sdf = pxr.UsdGeom, pxr.UsdShade, pxr.Sdf
    source_visuals = food.GetDefaultPrim().GetChild('base_link').GetChild('visuals')
    models = [p for p in source_visuals.GetChildren() if p.IsA(geom.Mesh)]
    if len(models) != 1 or models[0].GetChildren():
        raise ValueError('Expected one native food mesh')
    mesh = models[0]
    original_material, _ = shade.MaterialBindingAPI(mesh).ComputeBoundMaterial()
    if not original_material:
        raise ValueError('Food mesh has no material')
    root = dish.GetDefaultPrim()
    visuals = root.GetChild('base_link').GetChild('visuals')
    if not visuals or not root.GetChild('Looks'):
        raise ValueError('Dish is missing its native visual or material scope')
    material_path = root.GetPath().AppendPath('Looks/FoodMaterial')
    mesh_path = visuals.GetPath().AppendChild('food_surface')
    if dish.GetPrimAtPath(mesh_path) or dish.GetPrimAtPath(material_path):
        raise ValueError('Duplicate food surface')
    # Copy only the geometry and shading network, excluding the donor's
    # collisions, mass, articulation and object states.
    src, dst = food.GetRootLayer(), dish.GetRootLayer()
    if not sdf.CopySpec(src, original_material.GetPath(), dst, material_path):
        raise ValueError('Food material copy failed')
    # The native visual mesh references a prototype elsewhere in the donor
    # layer. Flatten just for geometry before copying it to a different model.
    with pxr.Usd.EditContext(food, food.GetSessionLayer()):
        mesh.SetInstanceable(False)
    geometry_layer = food.Flatten(False)
    if not sdf.CopySpec(geometry_layer, mesh.GetPath(), dst, mesh_path):
        raise ValueError('Food mesh copy failed')
    material = shade.Material.Get(dish, material_path)
    for prim in pxr.Usd.PrimRange(material.GetPrim()):
        for attr in prim.GetAttributes():
            if attr.GetTypeName() == sdf.ValueTypeNames.Asset:
                value = attr.Get()
                if value and value.path and not value.path.endswith('.mdl'):
                    texture = (encrypted_asset.parent / value.path).resolve(strict=True)
                    attr.Set(sdf.AssetPath(str(texture)))
    result = dish.GetPrimAtPath(mesh_path)
    shade.MaterialBindingAPI.Apply(result).Bind(material)
    xform = geom.Xformable(result)
    xform.ClearXformOpOrder()
    # OmniGibson normalizes XFormPrim to the unsuffixed translate, orient
    # and scale ops on load. Replace any transform inherited from the donor.
    for name in ('xformOp:translate', 'xformOp:orient', 'xformOp:scale'):
        result.RemoveProperty(name)
    xform.AddTranslateOp().Set(pxr.Gf.Vec3d(*recipe['offset']))
    xform.AddScaleOp().Set(pxr.Gf.Vec3f(*recipe['scale']))
    return result
