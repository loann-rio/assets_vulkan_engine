"""
Convert a pre-1.13 Minecraft world (Anvil .mca, numeric block ids) to Wavefront .obj files.

One .obj per region file, all in world coordinates (1 block = 1 unit, Y up), sharing one
texture atlas and one .mtl. Water and lava go in a separate "o" group with their own material.

Textures: by default simple placeholder textures are generated. To use real Minecraft
textures, pass a 1.12 client .jar / resource pack .zip, or a folder holding the
textures/blocks/*.png files:

    python3 mca_to_obj.py [world_dir] [output_dir] [--textures path]
"""

import glob
import io
import os
import random
import struct
import sys
import zipfile
import zlib

from PIL import Image


# ---------------------------------------------------------------- NBT / region reading

def read_nbt(buf, i, tag):
    if tag == 1:  return struct.unpack_from('>b', buf, i)[0], i + 1
    if tag == 2:  return struct.unpack_from('>h', buf, i)[0], i + 2
    if tag == 3:  return struct.unpack_from('>i', buf, i)[0], i + 4
    if tag == 4:  return struct.unpack_from('>q', buf, i)[0], i + 8
    if tag == 5:  return struct.unpack_from('>f', buf, i)[0], i + 4
    if tag == 6:  return struct.unpack_from('>d', buf, i)[0], i + 8

    if tag == 7:
        n = struct.unpack_from('>i', buf, i)[0]
        return buf[i + 4:i + 4 + n], i + 4 + n

    if tag == 8:
        n = struct.unpack_from('>H', buf, i)[0]
        return buf[i + 2:i + 2 + n].decode('utf8', 'replace'), i + 2 + n

    if tag == 9:
        item_tag, n = struct.unpack_from('>bi', buf, i)
        i += 5
        items = []
        for _ in range(n):
            value, i = read_nbt(buf, i, item_tag)
            items.append(value)
        return items, i

    if tag == 10:
        compound = {}
        while True:
            item_tag = buf[i]
            i += 1
            if item_tag == 0:
                return compound, i
            n = struct.unpack_from('>H', buf, i)[0]
            name = buf[i + 2:i + 2 + n].decode('utf8', 'replace')
            compound[name], i = read_nbt(buf, i + 2 + n, item_tag)

    if tag == 11:
        n = struct.unpack_from('>i', buf, i)[0]
        return struct.unpack_from('>%di' % n, buf, i + 4), i + 4 + 4 * n

    if tag == 12:
        n = struct.unpack_from('>i', buf, i)[0]
        return struct.unpack_from('>%dq' % n, buf, i + 4), i + 4 + 8 * n

    raise ValueError('unknown nbt tag %d' % tag)


def load_region(path):
    """Return {(chunk_x, chunk_z): (ids, metas)} with arrays indexed by (y * 16 + z) * 16 + x."""
    data = open(path, 'rb').read()
    chunks = {}

    for k in range(1024):
        offset = int.from_bytes(data[k * 4:k * 4 + 3], 'big') * 4096
        if not offset:
            continue

        length, compression = struct.unpack_from('>ib', data, offset)
        raw = data[offset + 5:offset + 4 + length]
        raw = zlib.decompress(raw) if compression == 2 else __import__('gzip').decompress(raw)

        root, _ = read_nbt(raw, 3 + struct.unpack_from('>H', raw, 1)[0], 10)
        level = root['Level']

        ids = bytearray(65536)
        add = None
        metas = bytearray(65536)

        for section in level.get('Sections', []):
            base = section['Y'] * 4096
            blocks = section['Blocks']
            nibbles = section['Data']
            ids[base:base + 4096] = blocks

            for j in range(4096):
                if blocks[j]:
                    metas[base + j] = (nibbles[j >> 1] >> ((j & 1) * 4)) & 15

            if 'Add' in section:
                if add is None:
                    add = {}
                for j in range(4096):
                    high = (section['Add'][j >> 1] >> ((j & 1) * 4)) & 15
                    if high:
                        add[base + j] = ids[base + j] | (high << 8)

        # ids above 255 are only used by mods, they are mapped to stone
        if add:
            for j in add:
                ids[j] = 1

        chunks[(level['xPos'], level['zPos'])] = (ids, metas)

    return chunks


# ---------------------------------------------------------------- block definitions

COLORS = ['white', 'orange', 'magenta', 'light_blue', 'yellow', 'lime', 'pink', 'gray',
          'silver', 'cyan', 'purple', 'blue', 'brown', 'green', 'red', 'black']
WOODS = ['oak', 'spruce', 'birch', 'jungle', 'acacia', 'big_oak']
STONES = ['stone', 'stone_granite', 'stone_granite_smooth', 'stone_diorite',
          'stone_diorite_smooth', 'stone_andesite', 'stone_andesite_smooth']
STONE_BRICKS = ['stonebrick', 'stonebrick_mossy', 'stonebrick_cracked', 'stonebrick_carved']

# textures of the material a slab / double slab is made of, by meta & 7
STONE_SLABS = [('stone_slab_top', 'stone_slab_top', 'stone_slab_side'),
               ('sandstone_top', 'sandstone_bottom', 'sandstone_normal'),
               'planks_oak', 'cobblestone', 'brick', 'stonebrick', 'nether_brick',
               ('quartz_block_top', 'quartz_block_bottom', 'quartz_block_side')]

SANDSTONE = ('sandstone_top', 'sandstone_bottom', 'sandstone_normal')
RED_SANDSTONE = ('red_sandstone_top', 'red_sandstone_bottom', 'red_sandstone_normal')
QUARTZ = ('quartz_block_top', 'quartz_block_bottom', 'quartz_block_side')

STAIRS = {53: 'planks_oak', 67: 'cobblestone', 108: 'brick', 109: 'stonebrick', 114: 'nether_brick',
          128: SANDSTONE, 134: 'planks_spruce', 135: 'planks_birch', 136: 'planks_jungle',
          156: QUARTZ, 163: 'planks_acacia', 164: 'planks_big_oak', 180: RED_SANDSTONE,
          203: 'purpur_block'}

FENCES = {85: 'planks_oak', 113: 'nether_brick', 188: 'planks_spruce', 189: 'planks_birch',
          190: 'planks_jungle', 191: 'planks_big_oak', 192: 'planks_acacia'}

FENCE_GATES = {107: 'planks_oak', 183: 'planks_spruce', 184: 'planks_birch', 185: 'planks_jungle',
               186: 'planks_big_oak', 187: 'planks_acacia'}

DOORS = {64: 'door_wood', 71: 'door_iron', 193: 'door_spruce', 194: 'door_birch',
         195: 'door_jungle', 196: 'door_acacia', 197: 'door_dark_oak'}

FLOWERS = ['flower_rose', 'flower_blue_orchid', 'flower_allium', 'flower_houstonia', 'flower_tulip_red',
           'flower_tulip_orange', 'flower_tulip_white', 'flower_tulip_pink', 'flower_oxeye_daisy']
DOUBLE_PLANTS = ['sunflower', 'syringa', 'grass', 'fern', 'rose', 'paeonia']
SAPLINGS = ['sapling_oak', 'sapling_spruce', 'sapling_birch', 'sapling_jungle', 'sapling_acacia',
            'sapling_roofed_oak']

# full cubes: a texture name, (top, bottom, side), or a function of meta returning one of those
CUBES = {
    1: lambda m: STONES[m] if m < 7 else 'stone',
    2: ('grass_top', 'dirt', 'grass_side'),
    3: lambda m: ['dirt', 'coarse_dirt', ('dirt_podzol_top', 'dirt', 'dirt_podzol_side')][m % 3],
    4: 'cobblestone',
    5: lambda m: 'planks_' + WOODS[m % 6],
    7: 'bedrock',
    12: lambda m: 'red_sand' if m == 1 else 'sand',
    13: 'gravel',
    14: 'gold_ore', 15: 'iron_ore', 16: 'coal_ore',
    17: lambda m: ('log_%s_top' % WOODS[m & 3], 'log_%s_top' % WOODS[m & 3], 'log_' + WOODS[m & 3]),
    18: lambda m: 'leaves_' + WOODS[m & 3],
    19: 'sponge', 20: 'glass', 21: 'lapis_ore', 22: 'lapis_block',
    23: ('furnace_top', 'furnace_top', 'furnace_side'),
    24: lambda m: ('sandstone_top', 'sandstone_bottom', ['sandstone_normal', 'sandstone_carved', 'sandstone_smooth'][m % 3]),
    25: 'noteblock',
    29: ('piston_top_sticky', 'piston_bottom', 'piston_side'),
    33: ('piston_top_normal', 'piston_bottom', 'piston_side'),
    34: 'piston_top_normal',
    35: lambda m: 'wool_colored_' + COLORS[m],
    41: 'gold_block', 42: 'iron_block',
    43: lambda m: [('stone_slab_top',) * 3, ('sandstone_top',) * 3][(m - 8) & 1] if m >= 8 else STONE_SLABS[m],
    45: 'brick',
    46: ('tnt_top', 'tnt_bottom', 'tnt_side'),
    47: ('planks_oak', 'planks_oak', 'bookshelf'),
    48: 'cobblestone_mossy', 49: 'obsidian', 52: 'mob_spawner',
    56: 'diamond_ore', 57: 'diamond_block',
    58: ('crafting_table_top', 'planks_oak', 'crafting_table_side'),
    61: ('furnace_top', 'furnace_top', 'furnace_side'),
    62: ('furnace_top', 'furnace_top', 'furnace_side'),
    73: 'redstone_ore', 74: 'redstone_ore',
    79: 'ice', 80: 'snow', 82: 'clay',
    84: ('jukebox_top', 'jukebox_side', 'jukebox_side'),
    86: ('pumpkin_top', 'pumpkin_top', 'pumpkin_side'),
    87: 'netherrack', 88: 'soul_sand', 89: 'glowstone',
    91: ('pumpkin_top', 'pumpkin_top', 'pumpkin_side'),
    95: lambda m: 'glass_' + COLORS[m],
    97: lambda m: ['stone', 'cobblestone', 'stonebrick', 'stonebrick_mossy', 'stonebrick_cracked', 'stonebrick_carved'][m % 6],
    98: lambda m: STONE_BRICKS[m & 3],
    99: 'mushroom_block_skin_brown', 100: 'mushroom_block_skin_red',
    103: ('melon_top', 'melon_top', 'melon_side'),
    110: ('mycelium_top', 'dirt', 'mycelium_side'),
    112: 'nether_brick',
    118: ('cauldron_top', 'cauldron_bottom', 'cauldron_side'),
    121: 'end_stone',
    123: 'redstone_lamp_off', 124: 'redstone_lamp_on',
    125: lambda m: 'planks_' + WOODS[(m & 7) % 6],
    129: 'emerald_ore', 133: 'emerald_block',
    137: 'command_block_side', 138: 'beacon',
    145: ('anvil_top_damaged_0', 'anvil_base', 'anvil_base'),
    152: 'redstone_block', 153: 'quartz_ore',
    154: ('hopper_top', 'hopper_outside', 'hopper_outside'),
    155: lambda m: [QUARTZ, ('quartz_block_chiseled_top', 'quartz_block_chiseled_top', 'quartz_block_chiseled')][m]
                   if m < 2 else ('quartz_block_lines_top', 'quartz_block_lines_top', 'quartz_block_lines'),
    158: ('furnace_top', 'furnace_top', 'furnace_side'),
    159: lambda m: 'hardened_clay_stained_' + COLORS[m],
    161: lambda m: 'leaves_' + WOODS[4 + (m & 1)],
    162: lambda m: ('log_%s_top' % WOODS[4 + (m & 1)], 'log_%s_top' % WOODS[4 + (m & 1)], 'log_' + WOODS[4 + (m & 1)]),
    165: 'slime',
    168: lambda m: ['prismarine_rough', 'prismarine_bricks', 'prismarine_dark'][m % 3],
    169: 'sea_lantern',
    170: ('hay_block_top', 'hay_block_top', 'hay_block_side'),
    172: 'hardened_clay', 173: 'coal_block', 174: 'ice_packed',
    179: lambda m: ('red_sandstone_top', 'red_sandstone_bottom', ['red_sandstone_normal', 'red_sandstone_carved', 'red_sandstone_smooth'][m % 3]),
    181: lambda m: ('red_sandstone_top',) * 3 if m >= 8 else RED_SANDSTONE,
    201: 'purpur_block', 202: ('purpur_pillar_top', 'purpur_pillar_top', 'purpur_pillar'),
    206: 'end_bricks',
}

# front texture of directional cubes, the facing comes from meta
FRONTS = {23: 'dispenser_front_horizontal', 61: 'furnace_front_off', 62: 'furnace_front_on',
          158: 'dropper_front_horizontal', 86: 'pumpkin_face_off', 91: 'pumpkin_face_on',
          58: 'crafting_table_front'}

SLABS = {44: lambda m: STONE_SLABS[m & 7],
         126: lambda m: 'planks_' + WOODS[(m & 7) % 6],
         182: lambda m: RED_SANDSTONE,
         205: lambda m: 'purpur_block'}

CROSS = {6: lambda m: SAPLINGS[(m & 7) % 6],
         30: lambda m: 'web',
         31: lambda m: 'fern' if m == 2 else 'tallgrass',
         32: lambda m: 'deadbush',
         37: lambda m: 'flower_dandelion',
         38: lambda m: FLOWERS[m % 9],
         39: lambda m: 'mushroom_brown',
         40: lambda m: 'mushroom_red',
         59: lambda m: 'wheat_stage_%d' % (m & 7),
         83: lambda m: 'reeds',
         104: lambda m: 'pumpkin_stem_disconnected',
         105: lambda m: 'melon_stem_disconnected',
         115: lambda m: 'nether_wart_stage_%d' % min(m & 3, 2),
         141: lambda m: 'carrots_stage_%d' % min((m & 7) // 2, 3),
         142: lambda m: 'potatoes_stage_%d' % min((m & 7) // 2, 3)}

INVISIBLE = {0, 26, 34, 36, 51, 63, 68, 69, 77, 117, 119, 127, 131, 132, 143, 144, 166, 176, 177, 198, 209, 217}

TRANSPARENT_CUBES = {18, 20, 52, 79, 95, 138, 161, 165}
LIQUIDS = {8: 'water_still', 9: 'water_still', 10: 'lava_still', 11: 'lava_still'}

OPAQUE = bytearray(256)
for block_id in CUBES:
    if block_id not in TRANSPARENT_CUBES:
        OPAQUE[block_id] = 1

# grayscale textures that the game colors by biome
TINTS = {'grass_top': (145, 189, 89), 'tallgrass': (145, 189, 89), 'fern': (145, 189, 89),
         'double_plant_grass_bottom': (145, 189, 89), 'double_plant_grass_top': (145, 189, 89),
         'double_plant_fern_bottom': (145, 189, 89), 'double_plant_fern_top': (145, 189, 89),
         'leaves_oak': (119, 171, 47), 'leaves_jungle': (119, 171, 47), 'leaves_acacia': (119, 171, 47),
         'leaves_big_oak': (119, 171, 47), 'leaves_spruce': (97, 153, 97), 'leaves_birch': (128, 167, 85),
         'vine': (119, 171, 47), 'waterlily': (32, 128, 48), 'redstone_dust_dot': (200, 20, 0),
         'pumpkin_stem_disconnected': (120, 180, 40), 'melon_stem_disconnected': (120, 180, 40)}

FACES = ('up', 'down', 'north', 'south', 'west', 'east')
NORMALS = {'up': (0, 1, 0), 'down': (0, -1, 0), 'north': (0, 0, -1),
           'south': (0, 0, 1), 'west': (-1, 0, 0), 'east': (1, 0, 0)}
OFFSETS = {'up': (0, 1, 0), 'down': (0, -1, 0), 'north': (0, 0, -1),
           'south': (0, 0, 1), 'west': (-1, 0, 0), 'east': (1, 0, 0)}

# horizontal faces in the order used by the furnace / pumpkin / stairs meta values
FURNACE_FACING = {2: 'north', 3: 'south', 4: 'west', 5: 'east'}
PUMPKIN_FACING = ['south', 'west', 'north', 'east']


def faces_of(textures):
    """Expand a cube texture spec into a {face: texture} dict."""
    if isinstance(textures, str):
        return {face: textures for face in FACES}
    top, bottom, side = textures
    return {'up': top, 'down': bottom, 'north': side, 'south': side, 'west': side, 'east': side}


def cube_faces(block_id, meta):
    spec = CUBES[block_id]
    faces = faces_of(spec(meta) if callable(spec) else spec)
    rotated = set()

    # logs, hay, quartz pillars, purpur pillars lying on the X or Z axis
    axis = None
    if block_id in (17, 162):
        axis = (meta >> 2) & 3
    elif block_id in (170, 202):
        axis = (meta >> 2) & 3
    elif block_id == 155 and meta in (3, 4):
        axis = meta - 2

    if axis == 1:
        faces['west'], faces['east'], faces['up'], faces['down'] = faces['up'], faces['down'], faces['north'], faces['north']
        rotated = {'up', 'down', 'north', 'south'}
    elif axis == 2:
        faces['north'], faces['south'], faces['up'], faces['down'] = faces['up'], faces['down'], faces['west'], faces['west']
        rotated = {'west', 'east'}
    elif axis == 3:
        faces = faces_of(faces['north'])

    if block_id in FRONTS:
        if block_id in (86, 91):
            front = PUMPKIN_FACING[meta & 3]
        elif block_id == 58:
            front = 'north'
        else:
            front = FURNACE_FACING.get(meta & 7, 'north')
        faces[front] = FRONTS[block_id]

    return faces, rotated


# ---------------------------------------------------------------- textures

PALETTE = {
    'stone': '7d7d7d', 'stone_granite': '9a6c58', 'stone_granite_smooth': 'a3725d', 'stone_diorite': 'bdbdbd',
    'stone_diorite_smooth': 'c4c4c6', 'stone_andesite': '858585', 'stone_andesite_smooth': '8a8a8c',
    'grass_top': '6d9e3f', 'dirt': '86603c', 'coarse_dirt': '77553b', 'dirt_podzol_top': '5b3f18',
    'dirt_podzol_side': '86603c', 'cobblestone': '7a7a7a', 'bedrock': '545454', 'sand': 'dbd3a0',
    'red_sand': 'a9581f', 'gravel': '847f7e', 'gold_ore': '8f8b7c', 'iron_ore': '88837f', 'coal_ore': '737373',
    'sponge': 'c3c04a', 'glass': 'd9f1f5', 'lapis_ore': '667086', 'lapis_block': '25438f',
    'furnace_top': '6e6e6e', 'furnace_side': '6e6e6e', 'furnace_front_off': '5a5a5a', 'furnace_front_on': '8a6a4a',
    'dispenser_front_horizontal': '5a5a5a', 'dropper_front_horizontal': '5a5a5a',
    'sandstone_top': 'dfd6a8', 'sandstone_bottom': 'd8cd96', 'sandstone_normal': 'd8cd9a',
    'sandstone_carved': 'd2c792', 'sandstone_smooth': 'dcd2a2', 'noteblock': '6a4632',
    'piston_top_sticky': '7ea05a', 'piston_top_normal': 'a08a62', 'piston_bottom': '6e6e6e', 'piston_side': '857a6a',
    'gold_block': 'f6d23e', 'iron_block': 'dcdcdc', 'brick': '96503f', 'tnt_top': 'a83a26',
    'tnt_bottom': 'a83a26', 'tnt_side': 'c84a2a', 'bookshelf': '6c5434', 'cobblestone_mossy': '687660',
    'obsidian': '14121e', 'mob_spawner': '1c2a3a', 'diamond_ore': '7f9294', 'diamond_block': '62dbd5',
    'crafting_table_top': '9a6e3e', 'crafting_table_side': '7a5a36', 'crafting_table_front': '7a5a36',
    'redstone_ore': '855e5e', 'ice': '91b5fd', 'ice_packed': '8db4fa', 'snow': 'f0fbfb', 'clay': 'a1a6b3',
    'jukebox_top': '6a4632', 'jukebox_side': '6a4632', 'pumpkin_top': 'c37a18', 'pumpkin_side': 'd8841c',
    'pumpkin_face_off': 'c27218', 'pumpkin_face_on': 'e0a030', 'netherrack': '6f3534', 'soul_sand': '544032',
    'glowstone': 'ab8754', 'stonebrick': '7a7a7a', 'stonebrick_mossy': '6c7962', 'stonebrick_cracked': '767676',
    'stonebrick_carved': '777777', 'mushroom_block_skin_brown': '8e6a52', 'mushroom_block_skin_red': 'b52725',
    'melon_top': '6f9330', 'melon_side': '709a2e', 'mycelium_top': '6f6370', 'mycelium_side': '7b6a62',
    'nether_brick': '2c1619', 'cauldron_top': '3e3e3e', 'cauldron_bottom': '2e2e2e', 'cauldron_side': '4a4a4a',
    'end_stone': 'dbdea0', 'redstone_lamp_off': '6a4024', 'redstone_lamp_on': 'c8a066', 'emerald_ore': '6f8c78',
    'emerald_block': '42cd6c', 'command_block_side': 'b08a6a', 'beacon': '7fd8d4', 'anvil_top_damaged_0': '444444',
    'anvil_base': '484848', 'redstone_block': 'ab1b09', 'quartz_ore': '7d5552', 'hopper_top': '3e3e3e',
    'hopper_outside': '444444', 'quartz_block_top': 'ebe5de', 'quartz_block_bottom': 'e8e2da',
    'quartz_block_side': 'ebe5de', 'quartz_block_chiseled': 'e7e1d8', 'quartz_block_chiseled_top': 'e7e1d8',
    'quartz_block_lines': 'e9e3dc', 'quartz_block_lines_top': 'e9e3dc', 'slime': '78c865',
    'prismarine_rough': '63a597', 'prismarine_bricks': '63ab9e', 'prismarine_dark': '335b4b',
    'sea_lantern': 'acc7be', 'hay_block_top': 'a68b0c', 'hay_block_side': 'b5970e', 'hardened_clay': '965c43',
    'coal_block': '151515', 'red_sandstone_top': 'a9561e', 'red_sandstone_bottom': 'a5541d',
    'red_sandstone_normal': 'ab571e', 'red_sandstone_carved': 'a8551d', 'red_sandstone_smooth': 'aa561e',
    'purpur_block': 'a77ba7', 'purpur_pillar': 'ab81ab', 'purpur_pillar_top': 'ab81ab', 'end_bricks': 'dbe1a3',
    'stone_slab_top': 'a8a8a8', 'stone_slab_side': '9e9e9e', 'water_still': '2f5fd8', 'lava_still': 'd8641a',
    'web': 'dcdcdc', 'tallgrass': '6d9e3f', 'fern': '5f8f3a', 'deadbush': '7a5a2a', 'flower_dandelion': 'f0e030',
    'mushroom_brown': '9a7458', 'mushroom_red': 'c83030', 'reeds': '94c065', 'pumpkin_stem_disconnected': '7aa832',
    'melon_stem_disconnected': '7aa832', 'rail_normal': '7a6a52', 'rail_golden': 'b09a40', 'rail_detector': '8a6a5a',
    'rail_activator': '8a4a3a', 'redstone_dust_dot': 'c81400', 'waterlily': '208030', 'torch_on': 'f0d040',
    'redstone_torch_on': 'd02010', 'ladder': '8a6a3a', 'vine': '3e7a1a', 'trapdoor': '7a5a32', 'iron_trapdoor': 'c8c8c8',
    'iron_bars': '6e6e6e', 'glass_pane_top': 'd9f1f5', 'cake_top': 'e8e0d8', 'cake_side': 'c89070',
    'cake_bottom': '8a5a3a', 'enchanting_table_top': '6a2828', 'enchanting_table_side': '2a1e2e',
    'enchanting_table_bottom': '14121e', 'endframe_top': '4a7a6a', 'endframe_side': 'c8c890',
    'flower_pot': '7a4232', 'farmland_wet': '4a2e18', 'farmland_dry': '74502e', 'cactus_top': '5a8a2a',
    'cactus_side': '4a7a22', 'cactus_bottom': '5a8a2a', 'repeater_off': 'a0a0a0', 'comparator_off': 'a0a0a0',
    'daylight_detector_top': 'b8a888', 'daylight_detector_side': '6a5a3a', 'gold_block_plate': 'f6d23e',
    'chest': 'a07832', 'ender_chest': '1c2a2a', 'bed': 'a02020',
}
for _i, _c in enumerate(['e9ecec', 'f07613', 'bd44b3', '3aafd9', 'f8c527', '70b919', 'ed8dac', '3e4447',
                         '8e8e86', '158991', '792aac', '35399d', '724728', '546d1b', 'a12722', '141519']):
    PALETTE['wool_colored_' + COLORS[_i]] = _c
for _i, _c in enumerate(['d1b1a1', 'a15325', '95586c', '716c89', 'ba8523', '677534', 'a14e4e', '392a23',
                         '876a61', '575b5b', '764656', '4a3b5b', '4d3323', '4c532a', '8f3d2e', '251610']):
    PALETTE['hardened_clay_stained_' + COLORS[_i]] = _c
for _i, _c in enumerate(['ffffff', 'd87f33', 'b24cd8', '6699d8', 'e5e533', '7fcc19', 'f27fa5', '4c4c4c',
                         '999999', '4c7f99', '7f3fb2', '334cb2', '664c33', '667f33', '993333', '191919']):
    PALETTE['glass_' + COLORS[_i]] = _c
    PALETTE['glass_pane_top_' + COLORS[_i]] = _c
for _i, _c in enumerate(['b8945f', '7f5e38', 'c8b77a', 'b1805c', 'ad5d32', '4c3318']):
    PALETTE['planks_' + WOODS[_i]] = _c
for _i, (_bark, _top) in enumerate([('6b5532', 'b0905a'), ('3b2712', '6f5532'), ('d7d7d2', 'c8b77a'),
                                    ('574519', 'b1805c'), ('686158', 'ad5d32'), ('3e2f17', '4c3318')]):
    PALETTE['log_' + WOODS[_i]] = _bark
    PALETTE['log_%s_top' % WOODS[_i]] = _top
for _i, _c in enumerate(['4a8a1e', '3d6a3d', '5a7a3a', '3a8a1a', '4a8a1e', '3a6a14']):
    PALETTE['leaves_' + WOODS[_i]] = _c
for _name in FLOWERS:
    PALETTE[_name] = 'd84040'
PALETTE.update({'flower_blue_orchid': '30a0e0', 'flower_allium': 'b060e0', 'flower_houstonia': 'e0e0f0',
                'flower_tulip_orange': 'f08030', 'flower_tulip_white': 'f0f0f0', 'flower_tulip_pink': 'f0a0c0',
                'flower_oxeye_daisy': 'f0f0d0'})
for _name in DOUBLE_PLANTS:
    PALETTE['double_plant_%s_bottom' % _name] = '5a8a2a'
    PALETTE['double_plant_%s_top' % _name] = {'sunflower': 'f0d020', 'syringa': 'c080d0', 'rose': 'd03030',
                                               'paeonia': 'f0a0c0'}.get(_name, '6d9e3f')
for _name in SAPLINGS:
    PALETTE[_name] = '4a7a1e'
for _name in DOORS.values():
    PALETTE[_name + '_lower'] = PALETTE[_name + '_upper'] = 'c8c8c8' if _name == 'door_iron' else '8a6a3a'
for _stage in range(8):
    PALETTE['wheat_stage_%d' % _stage] = 'b8a03a'
for _stage in range(4):
    PALETTE['carrots_stage_%d' % _stage] = '4a9a2a'
    PALETTE['potatoes_stage_%d' % _stage] = '4a9a2a'
for _stage in range(3):
    PALETTE['nether_wart_stage_%d' % _stage] = '8a1a1a'

CUTOUT_WORDS = ('flower', 'sapling', 'tallgrass', 'fern', 'deadbush', 'mushroom_brown', 'mushroom_red',
                'reeds', 'stem', 'wheat', 'carrots', 'potatoes', 'nether_wart', 'double_plant', 'web',
                'rail', 'redstone_dust', 'ladder', 'vine', 'torch', 'iron_bars', 'waterlily')


def generate_texture(name):
    """Placeholder texture: base color with noise and a few patterns guessed from the name."""
    rng = random.Random(name)
    base = PALETTE.get(name, 'ff00ff')
    r, g, b = int(base[0:2], 16), int(base[2:4], 16), int(base[4:6], 16)
    image = Image.new('RGBA', (16, 16))
    pixels = image.load()

    for y in range(16):
        for x in range(16):
            shade = rng.uniform(0.82, 1.12)
            color = [r, g, b]
            alpha = 255

            if name == 'grass_side' or name == 'mycelium_side' or name == 'dirt_podzol_side':
                top = {'grass_side': (109, 158, 63), 'mycelium_side': (111, 99, 112), 'dirt_podzol_side': (91, 63, 24)}[name]
                color = list(top) if y < 3 + (x * 7 % 3 == 0) else [134, 96, 60]
            elif name.startswith('planks') and y % 4 == 3:
                shade *= 0.75
            elif name in ('brick', 'stonebrick', 'nether_brick', 'end_bricks', 'prismarine_bricks') or name.startswith('stonebrick_'):
                if y % 8 == 7 or (x + (4 if y % 16 < 8 else 12)) % 16 == 0:
                    shade *= 0.65
            elif name.startswith('log_') and name.endswith('_top'):
                ring = int(((x - 7.5) ** 2 + (y - 7.5) ** 2) ** 0.5)
                if x in (0, 15) or y in (0, 15):
                    color = [int(c, 16) for c in (PALETTE[name[:-4]][0:2], PALETTE[name[:-4]][2:4], PALETTE[name[:-4]][4:6])]
                elif ring % 2:
                    shade *= 0.85
            elif name.startswith('log_'):
                if x % 4 == rng.randint(0, 3):
                    shade *= 0.8
            elif name.endswith('_ore'):
                if rng.random() < 0.18:
                    color = {'gold_ore': [250, 220, 60], 'iron_ore': [216, 175, 147], 'coal_ore': [30, 30, 30],
                             'diamond_ore': [90, 230, 225], 'redstone_ore': [200, 10, 10], 'lapis_ore': [30, 70, 180],
                             'emerald_ore': [40, 210, 100], 'quartz_ore': [230, 225, 215]}.get(name, color)
            elif name.startswith('glass'):
                if 0 < x < 15 and 0 < y < 15:
                    alpha = 70
                    shade = 1.0
            elif name.startswith('leaves'):
                if rng.random() < 0.12:
                    shade *= 0.6
            elif name.startswith('door') or name in ('trapdoor', 'iron_trapdoor'):
                if x in (0, 15) or y in (0, 15) or y == 7:
                    shade *= 0.7
            elif name.startswith('wool') or name.startswith('hardened_clay'):
                shade = rng.uniform(0.93, 1.05)

            if any(word in name for word in CUTOUT_WORDS):
                if name.startswith('rail'):
                    alpha = 255 if x in (2, 3, 12, 13) or y % 4 == 1 else 0
                elif name == 'ladder':
                    alpha = 255 if x in (2, 3, 12, 13) or y % 4 == 1 else 0
                elif name == 'redstone_dust_dot':
                    alpha = 255 if 5 <= x <= 10 and 5 <= y <= 10 else 0
                elif name == 'iron_bars':
                    alpha = 255 if x % 4 == 1 or y in (0, 15) else 0
                elif name in ('vine', 'waterlily', 'web'):
                    alpha = 255 if rng.random() < 0.55 else 0
                elif 'torch' in name:
                    alpha = 255
                else:
                    stalk = (x * 5 + y // 4) % 4 == 0 or (y < 6 and 4 <= x <= 11 and rng.random() < 0.6)
                    alpha = 255 if stalk and y > 1 else 0
                    if y < 6 and stalk and ('flower' in name or 'double_plant' in name and name.endswith('_top')):
                        color = [r, g, b]
                    elif 'flower' in name:
                        color = [70, 130, 40]

            pixels[x, y] = tuple(max(0, min(255, int(c * shade))) for c in color) + (alpha,)

    return image


def load_texture(name, source):
    """Load a texture from a 1.12 resource pack / jar / folder, or generate one."""
    if source is None:
        return generate_texture(name)

    data = None
    candidates = ['assets/minecraft/textures/blocks/%s.png' % name, 'textures/blocks/%s.png' % name, '%s.png' % name]

    if isinstance(source, zipfile.ZipFile):
        for candidate in candidates:
            if candidate in source.namelist():
                data = source.read(candidate)
                break
    else:
        for candidate in candidates:
            path = os.path.join(source, candidate)
            if os.path.exists(path):
                data = open(path, 'rb').read()
                break

    if data is None:
        print('  texture not found, generating placeholder:', name)
        return generate_texture(name)

    image = Image.open(io.BytesIO(data)).convert('RGBA')
    size = image.width
    image = image.crop((0, 0, size, size))  # animated textures are vertical strips

    if name in TINTS:
        tint = TINTS[name]
        r, g, b, a = image.split()
        r = r.point(lambda v: v * tint[0] // 255)
        g = g.point(lambda v: v * tint[1] // 255)
        b = b.point(lambda v: v * tint[2] // 255)
        image = Image.merge('RGBA', (r, g, b, a))

    return image.resize((16, 16), Image.NEAREST)


# ---------------------------------------------------------------- mesh building

class Mesh:
    def __init__(self):
        self.positions = []
        self.uvs = []
        self.position_index = {}
        self.uv_index = {}
        self.faces = []  # (material, normal index, [(v, vt)] * 4)
        self.textures = {}

    def texture_index(self, name):
        if name not in self.textures:
            self.textures[name] = len(self.textures)
        return self.textures[name]


NORMAL_INDEX = {(0, 1, 0): 1, (0, -1, 0): 2, (0, 0, -1): 3, (0, 0, 1): 4, (-1, 0, 0): 5, (1, 0, 0): 6}


def face_uv(face, x, y, z):
    if face == 'up':    return x, 1 - z
    if face == 'down':  return x, z
    if face == 'north': return 1 - x, y
    if face == 'south': return x, y
    if face == 'west':  return z, y
    return 1 - z, y


def box_corners(face, x0, y0, z0, x1, y1, z1):
    if face == 'up':    return [(x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)]
    if face == 'down':  return [(x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)]
    if face == 'north': return [(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)]
    if face == 'south': return [(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    if face == 'west':  return [(x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0)]
    return [(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]


def add_quad(mesh, material, texture, corners, normal, uvs):
    tile = mesh.texture_index(texture)
    indices = []

    for position, (u, v) in zip(corners, uvs):
        if position not in mesh.position_index:
            mesh.positions.append(position)
            mesh.position_index[position] = len(mesh.positions)

        uv = (tile, u, v)
        if uv not in mesh.uv_index:
            mesh.uvs.append(uv)
            mesh.uv_index[uv] = len(mesh.uvs)

        indices.append((mesh.position_index[position], mesh.uv_index[uv]))

    mesh.faces.append((material, NORMAL_INDEX.get(normal, 0), normal, indices))


def add_box(mesh, world, bx, by, bz, box, textures, rotated=(), material='blocks', cull=True):
    x0, y0, z0, x1, y1, z1 = box

    for face, texture in textures.items():
        if texture is None:
            continue

        on_border = {'up': y1 == 1, 'down': y0 == 0, 'north': z0 == 0,
                     'south': z1 == 1, 'west': x0 == 0, 'east': x1 == 1}[face]
        if cull and on_border:
            dx, dy, dz = OFFSETS[face]
            if OPAQUE[world.block(bx + dx, by + dy, bz + dz)[0]]:
                continue

        corners = box_corners(face, x0, y0, z0, x1, y1, z1)
        uvs = []
        for x, y, z in corners:
            u, v = face_uv(face, x, y, z)
            uvs.append((v, 1 - u) if face in rotated else (u, v))

        add_quad(mesh, material, texture,
                 [(bx + x, by + y, bz + z) for x, y, z in corners], NORMALS[face], uvs)


def add_cross(mesh, bx, by, bz, texture, height=1.0):
    a, b = 0.15, 0.85
    for p0, p1 in (((a, a), (b, b)), ((a, b), (b, a))):
        corners = [(p0[0], 0, p0[1]), (p1[0], 0, p1[1]), (p1[0], height, p1[1]), (p0[0], height, p0[1])]
        uvs = [(0, 0), (1, 0), (1, height), (0, height)]
        world_corners = [(bx + x, by + y, bz + z) for x, y, z in corners]

        # both sides, plants have no back face culling in the game
        add_quad(mesh, 'blocks', texture, world_corners, (0, 0, 0), uvs)
        add_quad(mesh, 'blocks', texture, world_corners[::-1], (0, 0, 0), uvs[::-1])


def add_flat(mesh, bx, by, bz, texture, height=1 / 16):
    corners = [(0, height, 0), (0, height, 1), (1, height, 1), (1, height, 0)]
    add_quad(mesh, 'blocks', texture, [(bx + x, by + y, bz + z) for x, y, z in corners],
             (0, 1, 0), [face_uv('up', x, y, z) for x, y, z in corners])


class World:
    def __init__(self, chunks):
        self.chunks = chunks

    def block(self, x, y, z):
        if y < 0 or y > 255:
            return 0, 0
        chunk = self.chunks.get((x >> 4, z >> 4))
        if chunk is None:
            return 0, 0
        i = (y * 16 + (z & 15)) * 16 + (x & 15)
        return chunk[0][i], chunk[1][i]


def connects(world, x, y, z, family):
    block_id = world.block(x, y, z)[0]
    return block_id in family or OPAQUE[block_id] or block_id in FENCE_GATES


def add_connected(mesh, world, bx, by, bz, texture, family, post, arms):
    """Fences, walls and panes: a center post plus arms toward connected neighbors."""
    textures = faces_of(texture)
    add_box(mesh, world, bx, by, bz, post, textures)

    lo, hi = post[0], post[3]
    for dx, dz, box in ((0, -1, (lo, 0, 0, hi, 1, lo)), (0, 1, (lo, 0, hi, hi, 1, 1)),
                        (-1, 0, (0, 0, lo, lo, 1, hi)), (1, 0, (hi, 0, lo, 1, 1, hi))):
        if not connects(world, bx + dx, by, bz + dz, family):
            continue
        for y0, y1 in arms:
            add_box(mesh, world, bx, by, bz, (box[0], y0, box[2], box[3], y1, box[5]), textures)


def add_block(mesh, water, world, bx, by, bz, block_id, meta):
    p = 1 / 16

    if block_id in CUBES:
        faces, rotated = cube_faces(block_id, meta)
        if block_id in TRANSPARENT_CUBES:
            for face in FACES:
                dx, dy, dz = OFFSETS[face]
                neighbor = world.block(bx + dx, by + dy, bz + dz)
                if neighbor[0] == block_id and block_id not in (18, 161):
                    faces[face] = None
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 1, 1), faces, rotated)

    elif block_id in LIQUIDS:
        texture = LIQUIDS[block_id]
        above = world.block(bx, by + 1, bz)[0]
        top = 1 if above in LIQUIDS else 14 / 16
        faces = {}
        for face in FACES:
            dx, dy, dz = OFFSETS[face]
            neighbor = world.block(bx + dx, by + dy, bz + dz)[0]
            same = (neighbor in (8, 9)) == (block_id in (8, 9)) and neighbor in LIQUIDS
            faces[face] = None if same else texture
        add_box(water, world, bx, by, bz, (0, 0, 0, 1, top, 1), faces, material='liquid')

    elif block_id in SLABS or block_id in STAIRS:
        if block_id in SLABS:
            textures = faces_of(SLABS[block_id](meta))
            upper = meta & 8
        else:
            textures = faces_of(STAIRS[block_id])
            upper = meta & 4

        y0, y1 = (0.5, 1) if upper else (0, 0.5)
        add_box(mesh, world, bx, by, bz, (0, y0, 0, 1, y1, 1), textures)

        if block_id in STAIRS:
            step_y = (0, 0.5) if upper else (0.5, 1)
            step = [(0.5, 0, 1, 1), (0, 0, 0.5, 1), (0, 0.5, 1, 1), (0, 0, 1, 0.5)][meta & 3]
            add_box(mesh, world, bx, by, bz, (step[0], step_y[0], step[1], step[2], step_y[1], step[3]), textures)

    elif block_id in CROSS:
        add_cross(mesh, bx, by, bz, CROSS[block_id](meta))

    elif block_id == 175:
        if meta & 8:
            below = world.block(bx, by - 1, bz)
            name = DOUBLE_PLANTS[below[1] % 6] if below[0] == 175 else 'grass'
            add_cross(mesh, bx, by, bz, 'double_plant_%s_top' % name)
        else:
            add_cross(mesh, bx, by, bz, 'double_plant_%s_bottom' % DOUBLE_PLANTS[meta % 6])

    elif block_id in (27, 28, 66, 157):
        add_flat(mesh, bx, by, bz, {27: 'rail_golden', 28: 'rail_detector', 66: 'rail_normal', 157: 'rail_activator'}[block_id])

    elif block_id == 55:
        add_flat(mesh, bx, by, bz, 'redstone_dust_dot', p / 4)

    elif block_id == 111:
        add_flat(mesh, bx, by, bz, 'waterlily', p / 4)

    elif block_id == 171:
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, p, 1), faces_of('wool_colored_' + COLORS[meta]))

    elif block_id == 78:
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, ((meta & 7) + 1) / 8, 1), faces_of('snow'))

    elif block_id in (70, 72, 147, 148):
        texture = {70: 'stone', 72: 'planks_oak', 147: 'gold_block', 148: 'iron_block'}[block_id]
        add_box(mesh, world, bx, by, bz, (p, 0, p, 1 - p, p, 1 - p), faces_of(texture))

    elif block_id in (93, 94, 149, 150):
        top = 'repeater_off' if block_id in (93, 94) else 'comparator_off'
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 2 * p, 1), faces_of((top, 'stone_slab_top', 'stone_slab_top')))

    elif block_id in (151, 178):
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 6 * p, 1),
                faces_of(('daylight_detector_top', 'daylight_detector_side', 'daylight_detector_side')))

    elif block_id in (50, 75, 76):
        texture = 'torch_on' if block_id == 50 else 'redstone_torch_on'
        dx, dz, dy = {1: (-5, 0, 3), 2: (5, 0, 3), 3: (0, -5, 3), 4: (0, 5, 3)}.get(meta, (0, 0, 0))
        add_box(mesh, world, bx, by, bz,
                ((7 + dx) * p, dy * p, (7 + dz) * p, (9 + dx) * p, (10 + dy) * p, (9 + dz) * p),
                faces_of(texture), cull=False)

    elif block_id in FENCES:
        add_connected(mesh, world, bx, by, bz, FENCES[block_id], FENCES,
                      (6 * p, 0, 6 * p, 10 * p, 1, 10 * p), [(6 * p, 9 * p), (12 * p, 15 * p)])

    elif block_id == 139:
        texture = 'cobblestone_mossy' if meta == 1 else 'cobblestone'
        add_connected(mesh, world, bx, by, bz, texture, {139},
                      (4 * p, 0, 4 * p, 12 * p, 1, 12 * p), [(0, 13 * p)])

    elif block_id in (101, 102, 160):
        texture = {101: 'iron_bars', 102: 'glass'}.get(block_id) or 'glass_' + COLORS[meta]
        add_connected(mesh, world, bx, by, bz, texture, {101, 102, 160, 20, 95},
                      (7 * p, 0, 7 * p, 9 * p, 1, 9 * p), [(0, 1)])

    elif block_id in FENCE_GATES:
        textures = faces_of(FENCE_GATES[block_id])
        if not meta & 4:
            box = (0, 6 * p, 7 * p, 1, 15 * p, 9 * p) if meta & 1 == 0 else (7 * p, 6 * p, 0, 9 * p, 15 * p, 1)
            add_box(mesh, world, bx, by, bz, box, textures)
        posts = [(0, 2 * p), (14 * p, 1)]
        for a, b in posts:
            box = (a, 5 * p, 7 * p, b, 1, 9 * p) if meta & 1 == 0 else (7 * p, 5 * p, a, 9 * p, 1, b)
            add_box(mesh, world, bx, by, bz, box, textures)

    elif block_id in DOORS:
        lower = meta if not meta & 8 else world.block(bx, by - 1, bz)[1]
        facing = lower & 3
        if lower & 4:
            facing = (facing + 1) % 4
        t = 3 * p
        box = [(0, 0, 0, t, 1, 1), (0, 0, 0, 1, 1, t), (1 - t, 0, 0, 1, 1, 1), (0, 0, 1 - t, 1, 1, 1)][facing]
        texture = DOORS[block_id] + ('_upper' if meta & 8 else '_lower')
        add_box(mesh, world, bx, by, bz, box, faces_of(texture))

    elif block_id in (96, 167):
        texture = 'trapdoor' if block_id == 96 else 'iron_trapdoor'
        t = 3 * p
        if meta & 4:
            box = [(0, 0, 1 - t, 1, 1, 1), (0, 0, 0, 1, 1, t), (1 - t, 0, 0, 1, 1, 1), (0, 0, 0, t, 1, 1)][meta & 3]
        else:
            box = (0, 1 - t, 0, 1, 1, 1) if meta & 8 else (0, 0, 0, 1, t, 1)
        add_box(mesh, world, bx, by, bz, box, faces_of(texture))

    elif block_id == 65:
        box = {2: (0, 0, 1 - p, 1, 1, 1), 3: (0, 0, 0, 1, 1, p), 4: (1 - p, 0, 0, 1, 1, 1)}.get(meta, (0, 0, 0, p, 1, 1))
        add_box(mesh, world, bx, by, bz, box, faces_of('ladder'), cull=False)

    elif block_id == 106:
        for bit, box in ((1, (0, 0, 1 - p, 1, 1, 1)), (2, (0, 0, 0, p, 1, 1)),
                         (4, (0, 0, 0, 1, 1, p)), (8, (1 - p, 0, 0, 1, 1, 1))):
            if meta & bit:
                add_box(mesh, world, bx, by, bz, box, faces_of('vine'), cull=False)
        if meta == 0:
            add_box(mesh, world, bx, by, bz, (0, 1 - p, 0, 1, 1, 1), faces_of('vine'), cull=False)

    elif block_id in (54, 146, 130):
        texture = 'ender_chest' if block_id == 130 else 'chest'
        add_box(mesh, world, bx, by, bz, (p, 0, p, 1 - p, 14 * p, 1 - p), faces_of(texture))

    elif block_id == 60:
        top = 'farmland_wet' if meta else 'farmland_dry'
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 15 * p, 1), faces_of((top, 'dirt', 'dirt')))

    elif block_id == 81:
        add_box(mesh, world, bx, by, bz, (p, 0, p, 1 - p, 1, 1 - p), faces_of(('cactus_top', 'cactus_bottom', 'cactus_side')))

    elif block_id == 92:
        add_box(mesh, world, bx, by, bz, (p, 0, p, 1 - p, 8 * p, 1 - p), faces_of(('cake_top', 'cake_bottom', 'cake_side')))

    elif block_id == 116:
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 12 * p, 1),
                faces_of(('enchanting_table_top', 'enchanting_table_bottom', 'enchanting_table_side')))

    elif block_id == 120:
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 13 * p, 1), faces_of(('endframe_top', 'end_stone', 'endframe_side')))

    elif block_id == 140:
        add_box(mesh, world, bx, by, bz, (5 * p, 0, 5 * p, 11 * p, 6 * p, 11 * p), faces_of('flower_pot'))

    elif block_id not in INVISIBLE:
        add_box(mesh, world, bx, by, bz, (0, 0, 0, 1, 1, 1), faces_of('stone'))
        return block_id

    return None


# ---------------------------------------------------------------- output

def build_atlas(texture_names, source, scale):
    """Pack every used texture in a square grid, upscaled with nearest filtering."""
    count = len(texture_names)
    columns = 1
    while columns * columns < count:
        columns *= 2

    tile = 16 * scale
    atlas = Image.new('RGBA', (columns * tile, columns * tile), (0, 0, 0, 0))

    for name, index in texture_names.items():
        image = load_texture(name, source).resize((tile, tile), Image.NEAREST)
        atlas.paste(image, ((index % columns) * tile, (index // columns) * tile))

    return atlas, columns


def write_obj(path, mesh, water, columns, mtl_name):
    inset = 0.5 / 16

    with open(path, 'w') as out:
        out.write('mtllib %s\n' % mtl_name)

        for x, y, z in mesh.positions + water.positions:
            out.write('v %g %g %g\n' % (x, y, z))

        for tile, u, v in mesh.uvs + water.uvs:
            column, row = tile % columns, tile // columns
            u = (column + inset + u * (1 - 2 * inset)) / columns
            v = 1 - (row + inset + (1 - v) * (1 - 2 * inset)) / columns
            out.write('vt %.6f %.6f\n' % (u, v))

        for normal in ((0, 1, 0), (0, -1, 0), (0, 0, -1), (0, 0, 1), (-1, 0, 0), (1, 0, 0)):
            out.write('vn %d %d %d\n' % normal)

        v_offset = len(mesh.positions)
        vt_offset = len(mesh.uvs)

        for name, part, dv, dvt in (('blocks', mesh, 0, 0), ('liquid', water, v_offset, vt_offset)):
            if not part.faces:
                continue
            out.write('o %s\nusemtl %s\n' % (name, name))
            for _, normal_index, _, corners in part.faces:
                for a, b, c in ((0, 1, 2), (0, 2, 3)):
                    out.write('f' + ''.join(
                        (' %d/%d/%d' % (corners[k][0] + dv, corners[k][1] + dvt, normal_index)) if normal_index
                        else (' %d/%d' % (corners[k][0] + dv, corners[k][1] + dvt))
                        for k in (a, b, c)) + '\n')


def main():
    args = sys.argv[1:]
    source = None
    if '--textures' in args:
        k = args.index('--textures')
        path = args[k + 1]
        del args[k:k + 2]
        source = zipfile.ZipFile(path) if os.path.isfile(path) else path

    world_dir = args[0] if args else os.path.dirname(os.path.abspath(__file__))
    out_dir = args[1] if len(args) > 1 else os.path.join(world_dir, 'obj')
    os.makedirs(out_dir, exist_ok=True)

    regions = {}
    for path in sorted(glob.glob(os.path.join(world_dir, 'region', 'r.*.*.mca'))):
        print('reading', os.path.basename(path))
        regions[os.path.basename(path)[:-4]] = load_region(path)

    all_chunks = {}
    for chunks in regions.values():
        all_chunks.update(chunks)
    world = World(all_chunks)

    # one texture list shared by every region so they can use the same atlas
    textures = {}
    meshes = {}
    unknown = set()

    for name, chunks in regions.items():
        mesh, water = Mesh(), Mesh()
        mesh.textures = water.textures = textures

        for (cx, cz), (ids, metas) in chunks.items():
            for i in range(65536):
                block_id = ids[i]
                if not block_id:
                    continue

                x = (cx << 4) | (i & 15)
                z = (cz << 4) | ((i >> 4) & 15)
                y = i >> 8

                # fast path: skip fully buried opaque cubes
                if OPAQUE[block_id] and 0 < y < 255:
                    lx, lz = i & 15, (i >> 4) & 15
                    if 0 < lx < 15 and 0 < lz < 15:
                        if (OPAQUE[ids[i + 1]] and OPAQUE[ids[i - 1]] and OPAQUE[ids[i + 16]]
                                and OPAQUE[ids[i - 16]] and OPAQUE[ids[i + 256]] and OPAQUE[ids[i - 256]]):
                            continue

                missing = add_block(mesh, water, world, x, y, z, block_id, metas[i])
                if missing:
                    unknown.add(missing)

        meshes[name] = (mesh, water)
        print('%s: %d quads, %d liquid quads' % (name, len(mesh.faces), len(water.faces)))

    if unknown:
        print('block ids without a model, drawn as stone:', sorted(unknown))

    atlas, columns = build_atlas(textures, source, scale=4)
    atlas.save(os.path.join(out_dir, 'minecraft_atlas.png'))

    with open(os.path.join(out_dir, 'minecraft.mtl'), 'w') as out:
        out.write('newmtl blocks\nKa 1 1 1\nKd 1 1 1\nKs 0 0 0\nillum 1\n'
                  'map_Kd minecraft_atlas.png\nmap_d minecraft_atlas.png\n\n')
        out.write('newmtl liquid\nKa 1 1 1\nKd 1 1 1\nKs 0 0 0\nd 0.7\nillum 1\n'
                  'map_Kd minecraft_atlas.png\n')

    for name, (mesh, water) in meshes.items():
        if not mesh.faces and not water.faces:
            continue
        path = os.path.join(out_dir, name + '.obj')
        write_obj(path, mesh, water, columns, 'minecraft.mtl')
        print('wrote', path)


if __name__ == '__main__':
    main()
