"""Construct the teammate ROS node command for WSL and its Windows worker."""
import json
import math
import os
import subprocess
import tempfile
from pathlib import Path, PureWindowsPath

from ament_index_python.packages import PackageNotFoundError, get_package_prefix


DEFAULT_CHECKOUT = next(
    (parent.parent / "voice-detect" for parent in Path(__file__).resolve().parents
     if (parent / "src/project_a_llm/setup.py").is_file()),
    Path("/mnt/d/Robotics/voice-detect"),
)


LIVE_FIELDS = {
    'threshold': (.65, -1, 1), 'margin': (.08, 0, 2),
    'window_seconds': (1.5, 1, 10), 'update_seconds': (.5, .1, 3),
    'sample_rate_hz': (48000, 16000, 192000),
}
EXTRA_NUMERIC_FIELDS = {
    'speaker_min_speech_seconds': (.45, .3, 3.0, False),
    'speech_gap_seconds': (.8, .2, 5.0, False),
    'vad_mode': (1, 0, 3, True),
    'calibration_seconds': (15.0, 5.0, 30.0, False),
    'max_clock_age_seconds': (0.0, 0.0, 3600.0, False),
}
CAPTURE_MODES = ('exclusive', 'shared', 'shared_raw')
LOCALIZATION_METHODS = ('speech_level', 'level', 'tdoa')


def live_paths():
    root = Path(os.environ.get("PROJECT_A_VOICE_DETECT_DIR", DEFAULT_CHECKOUT))
    config = Path(os.environ.get("PROJECT_A_VOICE_DETECT_CONFIG", root / "data/project_a_live.json"))
    return root, config


def _read_optional_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def resolve_geometry_path(root, array_config):
    candidate = Path(array_config)
    if not candidate.is_absolute() and PureWindowsPath(array_config).is_absolute():
        try:
            wsl = subprocess.check_output(["wslpath", "-u", str(array_config)], text=True).strip()
            return Path(wsl)
        except (OSError, subprocess.SubprocessError):
            pass
    return candidate if candidate.is_absolute() else (root / candidate)


def calibration_defaults(root, array_config):
    geo_path = resolve_geometry_path(root, array_config)
    with geo_path.open(encoding="utf-8-sig") as handle:
        geometry = json.load(handle)
    return geometry, geometry.get("level_reference_dbfs")


def normalize_geometry(raw, distances=None):
    if not isinstance(raw, dict):
        raw = {}
    robot_base = "robot_base_positions_mm" in raw
    positions = raw.get("robot_base_positions_mm" if robot_base else "positions_m", [])
    origin = raw.get("robot_base_array_origin_mm" if robot_base else "array_origin_m")
    source = raw.get("robot_base_calibration_source_mm" if robot_base else "calibration_source_m")
    return dict(
        coordinate_mode="robot_base_mm" if robot_base else "array_m",
        measured=bool(raw.get("geometry_measured", False)),
        positions=positions if isinstance(positions, list) else [],
        array_origin=origin if isinstance(origin, list) else None,
        calibration_source=source if isinstance(source, list) else None,
        clock_jump_samples=raw.get("clock_jump_samples", 256),
        max_extrapolation_seconds=raw.get("max_extrapolation_seconds", 30),
        robot_frame=raw.get("robot_frame"),
        level_reference_dbfs=raw.get("level_reference_dbfs"),
        distances=list(distances) if isinstance(distances, list) else [],
    )


def array_presets(root):
    level_cfg = _read_optional_json(root / "config/localization_level_test.json")
    level_geo = _read_optional_json(root / level_cfg.get("array_config", "config/array_level.json"))
    mi305 = None
    if level_geo:
        mi305 = dict(
            normalize_geometry(level_geo),
            array_config="config/array_level.json",
            device_names=level_cfg.get("device_names", []),
            sample_rate_hz=level_cfg.get("sample_rate_hz", 48000),
            microphone_count=level_cfg.get("microphone_count", 4),
        )
    tdoa_geo = _read_optional_json(root / "config/array.json")
    tdoa = dict(normalize_geometry(tdoa_geo), array_config="config/array.json") if tdoa_geo else None
    return mi305, tdoa


def upstream_pairing(root):
    try:
        data = json.loads((root / "data/ui_settings.json").read_text(encoding="utf-8-sig"))
        array = data.get("array", {})
        if not isinstance(array, dict):
            return None
        devices = array.get("devices", [])
        endpoints = array.get("device_endpoints", [])
        paired_ok = len(devices) in (3, 4) and len(endpoints) == len(devices) and all(endpoints)
        ui_geometry = dict(
            coordinate_mode="array_m" if array.get("coordinate_mode") == "array_m" else "robot_base_mm",
            measured=bool(array.get("measured", False)),
            positions=array.get("positions", []),
            array_origin=array.get("array_origin"),
            calibration_source=array.get("calibration_source"),
            clock_jump_samples=array.get("clock_jump_samples", 256),
            max_extrapolation_seconds=array.get("extrapolation", 30),
            robot_frame=array.get("robot_frame"),
            level_reference_dbfs=array.get("level_reference_dbfs"),
            distances=array.get("distances", []),
            live_method=array.get("live_method"),
            count=array.get("count"),
            mode=array.get("mode"),
        )
        if paired_ok:
            return dict(
                devices=devices,
                device_endpoints=endpoints,
                level_reference_dbfs=array.get("level_reference_dbfs"),
                geometry=ui_geometry,
            )
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _valid_num(value, low, high, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if integer:
        if isinstance(value, float) and not value.is_integer():
            return None
        value = int(value)
    else:
        value = float(value)
    if not low <= value <= high:
        return None
    return value


def _parse_optional_xyz(triple, label, limit):
    if triple is None:
        return None
    if not isinstance(triple, (list, tuple)) or len(triple) != 3:
        raise ValueError(f"請填入{label}的 X、Y、Z 三欄座標，或將三欄全留空")
    if all(item in (None, "") for item in triple):
        return None
    coords = []
    for axis, raw in zip("XYZ", triple):
        if raw in (None, ""):
            raise ValueError(f"請完整填入{label}的 X、Y、Z 三欄座標，或將三欄全留空")
        try:
            num = float(raw) if isinstance(raw, str) else raw
        except ValueError as exc:
            raise ValueError(f"{label} {axis} 座標須為有效數字") from exc
        checked = _valid_num(num, -limit, limit)
        if checked is None:
            raise ValueError(f"{label} {axis} 座標須介於 {-limit} 至 {limit}")
        coords.append(checked)
    return coords


def build_geometry_json(geo_input, count, *, require_valid_for_localization=False,
                        localization_method="speech_level", fallback_reference=None):
    if not isinstance(geo_input, dict):
        raise ValueError("座標設定格式無效")
    mode = geo_input.get("coordinate_mode", "array_m")
    if mode not in ("array_m", "robot_base_mm"):
        raise ValueError("座標格式須為工作台／陣列座標（m）或手臂 RobotBase（mm）")
    robot_base = mode == "robot_base_mm"
    limit = 100_000 if robot_base else 100
    measured = bool(geo_input.get("measured", False))
    if require_valid_for_localization and not measured:
        raise ValueError("啟用交付方向辨識前，請確認麥克風座標並勾選「座標已量測」")

    raw_rows = geo_input.get("positions", [])
    if not isinstance(raw_rows, list):
        raise ValueError("麥克風座標須為陣列")
    parsed_rows = []
    for idx in range(min(4, max(count, len(raw_rows)))):
        label = "ABCD"[idx]
        row = raw_rows[idx] if idx < len(raw_rows) else None
        if idx < count and require_valid_for_localization:
            if not isinstance(row, (list, tuple)) or len(row) < 3 or any(v in (None, "") for v in row[:3]):
                raise ValueError(f"請為麥克風 {label} 填入完整的 X、Y、Z 座標")
            coords = _parse_optional_xyz(row[:3], f"麥克風 {label}", limit)
            parsed_rows.append(coords)
        elif isinstance(row, (list, tuple)) and len(row) >= 3 and all(v not in (None, "") for v in row[:3]):
            parsed_rows.append(_parse_optional_xyz(row[:3], f"麥克風 {label}", limit))
        else:
            break

    if require_valid_for_localization:
        if len(parsed_rows) < count:
            raise ValueError(f"請為 A～{'ABCD'[count - 1]} 填入 {count} 組麥克風座標")
        active_pts = [tuple(pt) for pt in parsed_rows[:count]]
        if len(set(active_pts)) != count:
            raise ValueError("各支麥克風的 X、Y、Z 座標不可完全相同")
        # Collinearity check across first count points
        p0 = active_pts[0]
        vecs = [(p[0] - p0[0], p[1] - p0[1], p[2] - p0[2]) for p in active_pts[1:]]
        v1 = vecs[0]
        collinear = True
        for v2 in vecs[1:]:
            cross_sq = (
                (v1[1] * v2[2] - v1[2] * v2[1]) ** 2
                + (v1[2] * v2[0] - v1[0] * v2[2]) ** 2
                + (v1[0] * v2[1] - v1[1] * v2[0]) ** 2
            )
            if cross_sq > 1e-10:
                collinear = False
                break
        if collinear:
            raise ValueError("收音孔不可全部共線，請確認至少三支麥克風不在同一直線上")

    origin = _parse_optional_xyz(geo_input.get("array_origin"), "原點", limit)
    source = _parse_optional_xyz(geo_input.get("calibration_source"), "校準喇叭", limit)

    jump_raw = geo_input.get("clock_jump_samples", 256)
    jump = _valid_num(0 if jump_raw in (None, "") else jump_raw, 0, 65536, integer=True)
    if jump is None:
        raise ValueError("時間跳變補償點數須為 0～65536 的整數")

    extrap_raw = geo_input.get("max_extrapolation_seconds", 30)
    extrap = _valid_num(30 if extrap_raw in (None, "") else extrap_raw, 0, 3600)
    if extrap is None:
        raise ValueError("校準外推上限須介於 0～3600 秒")

    raw_distances = geo_input.get("distances", [])
    distances = []
    if isinstance(raw_distances, list):
        for idx, val in enumerate(raw_distances[:4]):
            if val in (None, ""):
                break
            try:
                num = float(val) if isinstance(val, str) else val
            except ValueError as exc:
                raise ValueError(f"麥克風 {'ABCD'[idx]} 的校準聲程須為數字") from exc
            checked = _valid_num(num, .001, 100)
            if checked is None:
                raise ValueError(f"麥克風 {'ABCD'[idx]} 的校準聲程須介於 0.001～100 m")
            distances.append(checked)

    if require_valid_for_localization and localization_method == "tdoa" and source is None and len(distances) < count:
        raise ValueError("時間差（TDOA）定位需填入校準喇叭座標（X、Y、Z），或填入各孔校準聲程（m）")

    out = dict(geometry_measured=measured)
    if robot_base:
        out["robot_base_positions_mm"] = parsed_rows
        if origin is not None:
            out["robot_base_array_origin_mm"] = origin
        if source is not None:
            out["robot_base_calibration_source_mm"] = source
    else:
        out["positions_m"] = parsed_rows
        if origin is not None:
            out["array_origin_m"] = origin
        if source is not None:
            out["calibration_source_m"] = source
        if geo_input.get("robot_frame") is not None:
            out["robot_frame"] = geo_input["robot_frame"]
    out["clock_jump_samples"] = jump
    out["max_extrapolation_seconds"] = extrap
    if fallback_reference is not None:
        out["level_reference_dbfs"] = fallback_reference
    return out, distances


def live_settings():
    root, path = live_paths()
    try:
        with path.open(encoding='utf-8-sig') as handle:
            config = json.load(handle)
            saved_at = os.fstat(handle.fileno()).st_mtime
    except FileNotFoundError:
        config, saved_at = {}, None
    profile = root / config.get('database', 'data/speakers.json')
    entries = []
    error = None
    try:
        data = json.loads(profile.read_text(encoding='utf-8-sig'))
        model = json.loads((root / 'models/model_info.json').read_text(encoding='utf-8'))
        if (not isinstance(data, dict) or data.get('schema') != 1
                or data.get('model_sha256') != model['sha256']
                or not isinstance(data.get('speakers'), dict)):
            raise ValueError('Profile 格式或模型版本不符')
        entries = sorted(data['speakers'])
    except FileNotFoundError:
        error = '找不到聲紋 profile 或模型資訊'
    except (TypeError, KeyError, ValueError) as exc:
        error = str(exc)

    mi305_preset, tdoa_preset = array_presets(root)
    array_config = config.get('array_config', 'config/array_level.json')
    try:
        raw_geometry, defaults = calibration_defaults(root, array_config)
    except (OSError, ValueError, TypeError, AttributeError):
        raw_geometry, defaults = {}, None
    if not raw_geometry and mi305_preset:
        raw_geometry, _ = (_read_optional_json(root / "config/array_level.json"), None)
    if defaults is None and mi305_preset:
        defaults = mi305_preset.get("level_reference_dbfs")

    pairing = upstream_pairing(root)
    selected = (pairing or {}) if config.get("devices_from_ui_pairing") else config
    devices = selected.get("devices", [])
    reference = config.get("calibration_reference_dbfs", selected.get("level_reference_dbfs", defaults))
    geometry = normalize_geometry(raw_geometry, config.get("calibration_distances_m"))
    extra = {key: config.get(key, spec[0]) for key, spec in EXTRA_NUMERIC_FIELDS.items()}
    return config, dict(
        saved_at=saved_at,
        settings={key: config.get(key, spec[0]) for key, spec in LIVE_FIELDS.items()},
        extra_settings=extra,
        enable_speaker_recognition=config.get('enable_speaker_recognition', True),
        enable_localization=config.get('enable_localization', False),
        microphone_count=config.get('microphone_count', len(devices) if len(devices) in (3, 4) else 4),
        capture_mode=config.get('capture_mode', 'exclusive'),
        localization_method=config.get("localization_method", "speech_level"),
        speaker_input_order=config.get("speaker_input_order", ["B", "A"]),
        device=next(iter(devices), None),
        profile_ids=entries,
        profile_error=error,
        profile_map=config.get('project_a_profile_map', {}),
        profile_path=str(profile),
        devices=devices,
        device_endpoints=selected.get("device_endpoints", []),
        array_config=array_config,
        geometry=geometry,
        mi305_preset=mi305_preset,
        tdoa_preset=tdoa_preset,
        upstream_pairing=pairing,
        default_level_reference_dbfs=defaults,
        level_reference_dbfs=reference,
        level_trim_db=config.get("level_trim_db", []),
    )


def write_live_settings(data, users):
    root, path = live_paths()
    config, details = live_settings()
    settings = data.get('settings')
    if not isinstance(settings, dict) or settings.keys() != LIVE_FIELDS.keys():
        raise ValueError('請填寫完整的即時辨識參數')
    for key, (_, low, high) in LIVE_FIELDS.items():
        value = settings[key]
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not low <= value <= high or not math.isfinite(value)
                or (key == 'sample_rate_hz' and not isinstance(value, int))):
            raise ValueError(f'{key} 須介於 {low} 至 {high}，取樣率須為整數')

    extra_updates = {}
    if isinstance(data.get('extra_settings'), dict):
        for key, (_, low, high, is_int) in EXTRA_NUMERIC_FIELDS.items():
            if key in data['extra_settings'] and data['extra_settings'][key] is not None:
                checked = _valid_num(data['extra_settings'][key], low, high, integer=is_int)
                if checked is None:
                    raise ValueError(f'{key} 須介於 {low} 至 {high}')
                extra_updates[key] = checked

    enable_speaker = data.get('enable_speaker_recognition', details.get('enable_speaker_recognition', True))
    if type(enable_speaker) is not bool:
        raise ValueError('enable_speaker_recognition 須為布林值')

    capture_mode = data.get('capture_mode', details.get('capture_mode', 'exclusive'))
    if capture_mode not in CAPTURE_MODES:
        raise ValueError('錄音模式須為獨佔、共享或共享 RAW')

    method = data.get('localization_method', details.get('localization_method', 'speech_level'))
    if method not in LOCALIZATION_METHODS:
        raise ValueError('定位方式須為人聲音量、所有聲音或時間差')

    device = data.get('device')
    if device is not None and (type(device) is not int or device < 0):
        raise ValueError('麥克風須為非負的 WASAPI 裝置編號')
    mappings = data.get('profile_map', {})
    if (not isinstance(mappings, dict) or any(
            profile not in details['profile_ids'] or not isinstance(user, str) or user not in users
            for profile, user in mappings.items())):
        raise ValueError('請將現有聲紋 profile 對應至已登記的工作台使用者')
    devices = data.get('devices', ([device] + config.get('devices', [])[1:] if device is not None else []))
    localization = data.get('enable_localization', details['enable_localization'])
    if (type(localization) is not bool or not isinstance(devices, list) or len(devices) > 4
            or any(type(channel) is not int or channel < 0 for channel in devices)
            or len(set(devices)) != len(devices)):
        raise ValueError('請選擇不同的 WASAPI 麥克風裝置')

    mic_count = data.get('microphone_count', len(devices) if len(devices) in (3, 4) else details.get('microphone_count', 4))
    if type(mic_count) is not int or mic_count not in (3, 4):
        raise ValueError('麥克風數量須為 3 或 4')

    old_endpoints = dict(zip(details['devices'], details['device_endpoints']))
    endpoints = data.get('device_endpoints', [old_endpoints.get(index) for index in devices])
    if (not isinstance(endpoints, list) or len(endpoints) != len(devices) or any(
            value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 512)
            for value in endpoints)):
        raise ValueError('麥克風配對資料不符，請重新掃描裝置')
    paired = [value.casefold() for value in endpoints if value is not None]
    if len(set(paired)) != len(paired):
        raise ValueError('每個孔位須使用不同的 Windows 裝置')

    array_config = data.get('array_config', details['array_config'])
    geometry_update = None
    if 'geometry' in data and data['geometry'] is not None:
        target_count = len(devices) if localization else mic_count
        if localization and len(devices) not in (3, 4):
            raise ValueError('方向辨識需依序設定三或四支麥克風')
        fallback_ref = details.get('default_level_reference_dbfs')
        geo_json, distances = build_geometry_json(
            data['geometry'],
            target_count,
            require_valid_for_localization=localization,
            localization_method=method,
            fallback_reference=fallback_ref,
        )
        try:
            inside_root = path.resolve().is_relative_to(root.resolve())
        except ValueError:
            inside_root = False
        if inside_root:
            geo_file = root / "data/project_a_array.json"
            array_config = "data/project_a_array.json"
        else:
            geo_file = path.with_name(path.stem + "_array.json")
            try:
                array_config = subprocess.check_output(
                    ["wslpath", "-w", str(geo_file.resolve())], text=True).strip()
            except (OSError, subprocess.SubprocessError):
                array_config = str(geo_file)
        geometry_update = (geo_file, geo_json)
        if distances:
            config['calibration_distances_m'] = distances
        else:
            config.pop('calibration_distances_m', None)
        config.update(microphone_count=target_count, array_config=array_config)
    elif localization:
        if len(devices) not in (3, 4):
            raise ValueError('方向辨識需依序設定三或四支麥克風')
        if not isinstance(array_config, str) or not array_config.strip():
            raise ValueError('請指定陣列校正檔')
        try:
            geometry, _ = calibration_defaults(root, array_config)
            positions = geometry.get('robot_base_positions_mm', geometry.get('positions_m', []))
            if geometry.get('geometry_measured') is not True or len(positions) < len(devices):
                raise ValueError('麥克風數須和已量測的校正檔一致')
        except (OSError, TypeError, AttributeError, json.JSONDecodeError) as error:
            raise ValueError('無法讀取陣列校正檔') from error
        config.update(microphone_count=len(devices), array_config=array_config)
    else:
        config['microphone_count'] = mic_count

    if 'level_reference_dbfs' in data:
        count = len(devices) if localization else mic_count
        reference = data['level_reference_dbfs']
        trims = data.get('level_trim_db', [0] * count)
        if reference is None:
            if trims not in ([], [0] * count):
                raise ValueError('調整增益前須填寫同點基準')
            for key in ('calibration_reference_dbfs', 'level_trim_db', 'level_reference_dbfs'):
                config.pop(key, None)
        else:
            for values, low, high in ((reference, -120, 0), (trims, -24, 24)):
                if (not isinstance(values, list) or len(values) != count or any(
                        _valid_num(value, low, high) is None for value in values)):
                    raise ValueError('請輸入各軌同點基準（−120～0 dBFS）及增益微調（−24～24 dB）')
            config.update(calibration_reference_dbfs=reference, level_trim_db=trims,
                          level_reference_dbfs=[ref - trim for ref, trim in zip(reference, trims)])

    if 'speaker_input_order' in data:
        order = data['speaker_input_order']
        active_limit = len(devices) if not localization else (len(devices) or mic_count)
        allowed_labels = tuple("ABCD"[:max(1, min(4, active_limit or 4))])
        if order in (None, "", []):
            config.pop('speaker_input_order', None)
        else:
            if (not isinstance(order, list)
                    or any(not isinstance(ch, str) or ch not in "ABCD" for ch in order)
                    or len(set(order)) != len(order)):
                raise ValueError('聲紋收音優先順序須由不重複的 A～D 組成')
            filtered = [ch for ch in order if ch in allowed_labels]
            if filtered and (localization or len(devices) > 1):
                config['speaker_input_order'] = filtered
            else:
                config.pop('speaker_input_order', None)
    elif not localization and len(devices) <= 1:
        config.pop('speaker_input_order', None)

    config.update(
        settings,
        **extra_updates,
        devices=devices,
        device_endpoints=endpoints,
        devices_from_ui_pairing=False,
        enable_localization=localization,
        localization_method=method,
        capture_mode=capture_mode,
        speaker_thresholds_from_ui=False,
        project_a_profile_map=mappings,
        enable_speaker_recognition=enable_speaker,
    )
    config.setdefault('database', 'data/speakers.json')
    if geometry_update is not None:
        save_config(*geometry_update)
    save_config(path, config)
    return live_settings()[1]


def save_config(path, config):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write('\n')
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_profile_map(mappings, users):
    """Save only profile→workbench user; Jarvis reads it per turn, no node restart needed."""
    _, path = live_paths()
    config, details = live_settings()
    if (not isinstance(mappings, dict) or any(
            profile not in details['profile_ids'] or not isinstance(user, str) or user not in users
            for profile, user in mappings.items())):
        raise ValueError('請將現有聲紋 profile 對應至已登記的工作台使用者')
    config['project_a_profile_map'] = mappings
    save_config(path, config)
    return live_settings()[1]


def mapped_profile(profile):
    _, path = live_paths()
    if not path.is_file():
        return profile
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    return config.get('project_a_profile_map', {}).get(profile, profile)


def windows_inputs():
    root, _ = live_paths()
    python = root / '.venv-audio/Scripts/python.exe'
    code = ('import json; from src.audio_transport import wasapi_inputs; '
            'print(json.dumps([dict(item, id=item["index"]) for item in wasapi_inputs()]))')
    try:
        output = subprocess.check_output([str(python), '-X', 'utf8', '-c', code],
                                         cwd=root, encoding='utf-8', timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('無法列出 Windows WASAPI 裝置，請檢查 voice-detect 環境') from exc
    return json.loads(output)


def voice_detect_command():
    root, config = live_paths()
    python = root / ".venv-audio/Scripts/python.exe"
    bridge = Path(__file__).resolve().with_name("voice_worker_bridge.py")
    for path, hint in ((root / "voice_app.py", "請取得組員 voice-detect 專案"),
                       (python, "請先在 Windows 執行 voice-detect 的 setup.cmd"),
                       (config, "請先建立聲紋設定 data/project_a_live.json，參閱對接指南")):
        if not path.is_file():
            raise ValueError(f"{hint}（缺少 {path}）")
    try:
        executable = Path(get_package_prefix("voice_detect_node")) / "lib/voice_detect_node/speaker_identity"
    except PackageNotFoundError as error:
        raise ValueError("尚未建置 voice_detect_node，或目前終端尚未 source install/setup.bash") from error

    def windows_path(path):
        return subprocess.check_output(["wslpath", "-w", str(path.resolve())], text=True).strip()

    if bridge.is_file():
        worker = [str(python), "-X", "utf8", "-u", windows_path(bridge),
                  windows_path(root), windows_path(config)]
    else:
        worker = [str(python), "-X", "utf8", "-u", windows_path(root / "voice_app.py"),
                  "live", "--config", windows_path(config)]
    return [str(executable), "--ros-args", "-p", "worker_command:=" + json.dumps(worker)]


def voice_test_ui_command():
    root, _ = live_paths()
    python = root / ".venv-audio/Scripts/python.exe"
    app = root / "voice_app.py"
    if not python.is_file() or not app.is_file():
        raise ValueError("請先在 Windows 完成 voice-detect 的 setup.cmd")
    windows_app = subprocess.check_output(["wslpath", "-w", str(app.resolve())], text=True).strip()
    return [str(python), "-X", "utf8", "-u", windows_app, "ui", "--no-browser"]
