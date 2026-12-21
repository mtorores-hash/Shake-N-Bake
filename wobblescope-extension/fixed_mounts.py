"""Axis presets for the supplied K1 Max R04 sensor carriers."""

from copy import deepcopy


K1_MAX_PRESET = 'k1-max-r04-fixed'
# Mux order. The signed local X axis is vertical in each keyed carrier.
K1_MAX_MOUNTS = (
    ('M-FL', 1), ('U-RL', -1), ('B-FL', 1), ('M-FR', -1),
    ('B-FR', -1), ('U-RR', 1), ('U-FL', 1), ('U-FR', -1),
)


def k1_max_layout(cad_layout):
    layout = deepcopy(cad_layout)
    by_site = {sensor['location_id']: sensor for sensor in cad_layout['sensors']}
    rear_left = deepcopy(by_site['U-RR'])
    rear_left['position_mm'][0] *= -1
    right_mid = deepcopy(by_site['U-FR'])
    right_mid['position_mm'] = [
        (top + bottom) / 2 for top, bottom in
        zip(by_site['U-FR']['position_mm'], by_site['B-FR']['position_mm'])
    ]
    by_site.update({'U-RL': rear_left, 'M-FR': right_mid})
    layout.update(id=K1_MAX_PRESET, name='K1 Max R04 fixed mounts')
    layout['sensors'] = [
        {**deepcopy(by_site[site]), 'id': f'S{index + 1:02}', 'location_id': site}
        for index, (site, _) in enumerate(K1_MAX_MOUNTS)
    ]
    return layout


def axis_map(profile):
    if profile.get('model') != 'k1-max':
        return {}
    sensors = profile.get('layout', {}).get('sensors', [])
    sites = {sensor['id']: sensor.get('location_id') for sensor in sensors}
    expected = {f'S{index + 1:02}': site for index, (site, _) in enumerate(K1_MAX_MOUNTS)}
    if sites != expected:
        return {}
    result = {}
    for index, (site, up) in enumerate(K1_MAX_MOUNTS):
        outward = -1 if site.endswith('L') else 1
        result[f'S{index + 1:02}'] = {
            'site': site, 'mux_port': index, 'source': 'fixed_mount',
            'orientation': [[0, 0, outward], [0, -outward * up, 0], [up, 0, 0]],
        }
    return result
