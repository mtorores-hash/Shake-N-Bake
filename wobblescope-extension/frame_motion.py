"""Frame measurements on a common time grid for Maxine's installed array."""
import numpy as np

from analysis import spectrum
from fixed_mounts import K1_MAX_MOUNTS


MAXINE_SITES = tuple(site for site, _ in K1_MAX_MOUNTS)
FRONT_CORNERS = ('B-FL', 'B-FR', 'U-FL', 'U-FR')

def installed_axis_map(site, gravity):
    if site not in MAXINE_SITES or abs(gravity[0]) < 8.5 or np.max(np.abs(gravity[1:])) > 1.7:
        return None
    local_x = np.array([0, 0, np.sign(gravity[0])])
    local_z = np.array([-1 if site.endswith('L') else 1, 0, 0])
    return np.column_stack((local_x, np.cross(local_z, local_x), local_z))

def frame_motion(session, low, high, idle_until, frequency_marks):
    sensors = session['sensors']
    if tuple(sensor.get('location_id') for sensor in sensors) != MAXINE_SITES:
        return None
    if any(
        sensor.get('mux_channel') != i
        or sensor.get('position_mm') is None
        or any(sensor.get('quality', {}).get(k) for k in
               ('gaps', 'overflows', 'possible_overflows', 'gpio_sequence_gaps', 'clipped_samples'))
        for i, sensor in enumerate(sensors)
    ):
        return None

    samples = [np.asarray(sensor['samples'], dtype=float) for sensor in sensors]
    if any(len(rows) < 40 or np.any(np.diff(rows[:, 0]) <= 0) for rows in samples):
        return None
    start = max(low, *(rows[0, 0] for rows in samples))
    end = min(high, *(rows[-1, 0] for rows in samples))
    step = max(float(np.median(np.diff(rows[:, 0]))) for rows in samples)
    if end - start < 10 or not 0 < step <= .003:
        return None
    time = np.arange(start, end, step)
    signals = []
    for sensor, rows, site in zip(sensors, samples, MAXINE_SITES):
        recorded = sensor.get('orientation') if sensor.get('quality', {}).get('axes_verified') else None
        orientation = np.asarray(recorded) if recorded is not None else None
        if orientation is None:
            idle = rows[rows[:, 0] < idle_until, 1:]
            if len(idle) < 40:
                return None
            orientation = installed_axis_map(site, idle.mean(axis=0))
            if orientation is None:
                return None
        axes = rows[:, 1:] @ orientation.T
        signals.append(np.column_stack([np.interp(time, rows[:, 0], axis) for axis in axes.T]))

    positions = np.asarray([sensor['position_mm'] for sensor in sensors]) / 1000
    reference = [MAXINE_SITES.index(site) for site in FRONT_CORNERS]
    relative = positions - positions[reference].mean(axis=0)
    model = np.stack([np.column_stack((np.eye(3), np.cross(np.eye(3), p).T)) for p in relative])
    fit = model[reference].reshape(-1, 6)
    if np.linalg.matrix_rank(fit) < 6:
        return None
    measured = np.stack(signals, axis=1)
    removed = measured - (measured[:, reference].reshape(len(time), -1)
                          @ np.linalg.pinv(fit).T @ model.reshape(-1, 6).T).reshape(measured.shape)
    outputs = {}
    references = {}
    for name, values in (('total', measured), ('residual', removed)):
        spectra = {}
        response = [{
            'sensor': sensor['id'], 'bins': [], 'timedAmplitudeUsable': False,
        } for sensor in sensors]
        for sensor, motion in zip(sensors, values.transpose(1, 0, 2)):
            spectra[sensor['id']] = spectrum({'samples': np.column_stack((time, motion))}, 3)
        shapes = {}
        for (freq, first), (next_freq, last) in zip(frequency_marks, frequency_marks[1:]):
            if next_freq != freq + 1 or not first < last or freq >= .45 / step:
                continue
            length = last - first
            a, b = np.searchsorted(time, (first + .2 * length, last - .2 * length))
            if b - a < 32:
                continue
            window = values[a:b]
            centered = time[a:b] - (first + last) / 2
            phase = 2 * np.pi * ((freq + .5) * centered + .5 * centered**2 / length)
            basis = np.column_stack((np.cos(phase), np.sin(phase), np.ones(len(phase))))
            weight = np.sqrt(np.hanning(len(phase)))[:, None]
            coefficients = np.linalg.lstsq(basis * weight, window.reshape(len(window), -1) * weight, rcond=None)[0]
            displacement = (-(coefficients[0] - 1j * coefficients[1]) / (2 * np.pi * (freq + .5))**2).reshape(-1, 3)
            # Use the same phase origin and scale for both variants.
            if name == 'total':
                phase_reference = displacement.flat[np.argmax(np.abs(displacement))]
                common_phase = np.exp(-1j * np.angle(phase_reference))
                scale = max(float(np.max(np.abs(displacement))), 1e-15)
                references[freq] = common_phase, scale
            else:
                common_phase, scale = references[freq]
            normalized = displacement * common_phase / scale
            shapes.setdefault(str(freq), {})['nodes'] = [
                {'id': sensor['id'], 'location_id': sensor['location_id'], 'position': sensor['position_mm'],
                 'normalized_real': value.real.tolist(), 'normalized_imag': value.imag.tolist(),
                 'phase_resolved': True}
                for sensor, value in zip(sensors, normalized)
            ]
            for trace, rms in zip(response, np.sqrt(np.var(window, axis=0).sum(axis=1))):
                trace['bins'].append({'freq': freq, 'rms': float(rms)})
                trace['timedAmplitudeUsable'] = True
        outputs[name] = {'spectra': spectra, 'response': response, 'shapes': shapes}
    return outputs
