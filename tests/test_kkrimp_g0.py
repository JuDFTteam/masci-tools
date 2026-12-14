"""Tests for masci_tools.io.kkrimp_g0: KKRimp's starting inverse Jacobian (G0FILE)."""
import struct
import tempfile
from pathlib import Path

import numpy as np
import pytest

from masci_tools.io.kkr_params import kkrparams
from masci_tools.io.kkrimp_g0 import (G0Basis, check_layout, check_response, g0_vectors, lookup_response, read_g0file,
                                      read_g0proj, read_potential_layout, secant_pairs, write_g0file)

N_MESH, K_NS = 12, 7  # 12 radial points, non-spherical channels from index 7 on


def _orthonormal(rng, rows, cols):
    q, _ = np.linalg.qr(rng.normal(size=(rows, cols)))
    return q[:, :cols]


@pytest.fixture(name='basis')
def fixture_basis():
    """Three sites (impurity and two first-shell sites), two spins, LMAX 2, two radial functions per block."""
    rng = np.random.default_rng(1)
    roles = ['imp', 'sh1', 'sh1']
    weights = [rng.uniform(0.5, 2.0, N_MESH) for _ in roles]
    blocks = [('imp', 0), ('sh1', 0), ('sh1', 1)]
    angular = {('imp', 0): np.ones((1, 1)), ('sh1', 0): np.full((2, 1), 2**-0.5), ('sh1', 1): _orthonormal(rng, 6, 2)}
    radial = {}
    for c in (0, 1):
        for role, l in blocks:
            radial[(role, c, l)] = _orthonormal(rng, N_MESH if l == 0 else N_MESH - K_NS, 2)
    return G0Basis(roles=roles,
                   weights=weights,
                   k_ns=[K_NS] * 3,
                   r_max=[2.0, 2.5, 2.5],
                   radial=radial,
                   angular=angular,
                   blocks=blocks,
                   nspin=2,
                   lmax=2)


def x_of_mixer(basis, vec):
    """Reference: the metric coordinates of a mixer vector, as ``{(site, c, (l, m)): array}``, written out
    independently of the module's mapping."""
    seg = {(s, a, lm): vec[i0:i1] for s, a, lm, i0, i1 in basis.mixer_segments()}
    out = {}
    for (s, a, lm), _ in seg.items():
        if s:
            continue
        up, dn = seg[(0, a, lm)], seg[(1, a, lm)]
        l = lm[0]
        w = basis.weights[a] / basis.r_max[a]**3
        sw = np.sqrt(w) if l == 0 else np.sqrt(w[K_NS:] / (4 * np.pi))
        for c, val in ((0, 0.5 * (up + dn)), (1, 0.5 * (up - dn))):
            out[(a, c, lm)] = sw * (val if l == 0 else val[1:])
    return out


def basis_coordinates(basis, vec):
    """Reference: :math:`B^T x(vec)` from :func:`x_of_mixer`."""
    x = x_of_mixer(basis, vec)
    sites_of = {role: [a for a, r in enumerate(basis.roles) if r == role] for role, _ in basis.blocks}
    out = []
    for role, c, l, j, k in basis.labels:
        u, a_mat = basis.radial[(role, c, l)][:, k], basis.angular[(role, l)]
        out.append(
            sum(a_mat[si * (2 * l + 1) + mi, j] * (u @ x[(site, c, (l, m))])
                for si, site in enumerate(sites_of[role])
                for mi, m in enumerate(range(-l, l + 1))))
    return np.array(out)


def test_g0file_roundtrip():
    rng = np.random.default_rng(0)
    d, e = rng.normal(size=(3, 7)), rng.normal(size=(3, 7))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'G0FILE'
        write_g0file(path, d, e)
        raw = path.read_bytes()
        assert struct.unpack('<3i', raw[:12]) == (1, 7, 3)
        d2, e2 = read_g0file(path)
    assert np.array_equal(d, d2) and np.array_equal(e, e2)


def test_g0file_empty_and_bad_version():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'G0FILE'
        write_g0file(path, np.zeros((0, 5)), np.zeros((0, 5)))
        assert path.read_bytes() == struct.pack('<3i', 1, 5, 0)
        path.write_bytes(struct.pack('<3i', 2, 5, 0))
        with pytest.raises(ValueError, match='version'):
            read_g0file(path)


def test_g0file_from_handle_and_bytes_and_short():
    d, e = np.ones((2, 3)), np.zeros((2, 3))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'G0FILE'
        write_g0file(path, d, e)
        with open(path, 'rb') as handle:
            d2, _ = read_g0file(handle)
        np.testing.assert_array_equal(read_g0file(path.read_bytes())[0], d2)
    np.testing.assert_array_equal(d2, d)
    for raw in (b'', b'\x01\x00\x00\x00'):
        with pytest.raises(ValueError, match='header'):
            read_g0file(raw)
    with pytest.raises(ValueError, match='header'):
        read_g0file(struct.pack('<3i', 1, 5, -1))
    with pytest.raises(ValueError, match='header'):
        read_g0proj(b'\x01\x00')


def test_basis_refuses_nspin_other_than_two(basis):
    arrays, attributes = basis.to_arrays()
    with pytest.raises(ValueError, match='NSPIN=2'):
        G0Basis.from_arrays(arrays, {**attributes, 'nspin': 1})


def test_basis_refuses_blocks_outside_lmax(basis):
    arrays, attributes = basis.to_arrays()
    with pytest.raises(ValueError, match='do not fit lmax'):
        G0Basis.from_arrays(arrays, {**attributes, 'lmax': 1})  # l = 1 block, no non-spherical mixing at LMAX 1
    blocks = attributes['blocks'] + [['sh1', 5]]
    with pytest.raises(ValueError, match='do not fit lmax'):
        G0Basis.from_arrays(arrays, {**attributes, 'blocks': blocks})  # 5 > 2 * lmax


def test_basis_equality_is_identity(basis):
    again = G0Basis.from_arrays(*basis.to_arrays())
    assert basis == basis and again != basis  # no array-truth ValueError #pylint: disable=comparison-with-itself


def test_layout_size(basis):
    # per spin and site: the spherical channel on 12 points, 24 non-spherical channels on 12 - 7 + 1 points
    assert basis.imap == 2 * 3 * (N_MESH + 24 * (N_MESH - K_NS + 1))
    assert len(basis.labels) == 2 * (1 + 1 + 2) * 2


def test_dual_vectors_give_basis_coordinates(basis):
    """e_k . R is the k-th basis coordinate of R in the metric W, for any mixer-layout R."""
    dual = basis.mixer_columns(weighted=True)
    r = np.random.default_rng(2).normal(size=basis.imap)
    np.testing.assert_allclose(dual @ r, basis_coordinates(basis, r), rtol=1e-12, atol=1e-12)


def test_basis_is_orthonormal_in_w(basis):
    shapes = basis.mixer_columns(weighted=False)
    gram = np.array([basis_coordinates(basis, v) for v in shapes])
    np.testing.assert_allclose(gram, np.eye(len(basis.labels)), atol=1e-12)


def test_g0_inverts_the_response_inside_and_keeps_the_scalar_step_outside(basis):
    """KKRimp's step G0 R = alpha P R + sum_k d_k (e_k . R): inside the basis it is E^-1 applied to R's
    coordinates, outside it the scalar step alpha P."""
    rng = np.random.default_rng(3)
    n = len(basis.labels)
    response = np.eye(n) * 5 + 0.3 * rng.normal(size=(n, n))
    mixfac, fcm = 0.01, 2.0
    d, e = g0_vectors(basis, response, mixfac, fcm)
    shapes = basis.mixer_columns(weighted=False)

    def step(r):
        up, dn = r[:len(r) // 2], r[len(r) // 2:]
        plus, minus = 0.5 * (up + dn), 0.5 * (up - dn)
        scalar = np.concatenate([mixfac * plus + fcm * mixfac * minus, mixfac * plus - fcm * mixfac * minus])
        return scalar + d.T @ (e @ r)

    y = rng.normal(size=n)
    r_in = shapes.T @ y
    np.testing.assert_allclose(basis_coordinates(basis, step(r_in)), np.linalg.solve(response, y), rtol=1e-10)

    r_out = rng.normal(size=basis.imap)
    r_out -= shapes.T @ basis_coordinates(basis, r_out)  # remove the part inside the basis
    assert np.abs(basis_coordinates(basis, r_out)).max() < 1e-12
    np.testing.assert_allclose(e @ r_out, 0.0, atol=1e-12)  # so the step is the scalar one there


def test_g0_on_the_charge_channel_only(basis):
    idx = basis.column_index((0,))
    d, e = g0_vectors(basis, np.eye(len(idx)) * 3, 0.01, 2.0, channels=(0,))
    assert d.shape == (len(idx), basis.imap)
    with pytest.raises(ValueError, match='shape'):
        g0_vectors(basis, np.eye(len(idx)), 0.01, 2.0)


def test_basis_arrays_roundtrip(basis):
    arrays, attributes = basis.to_arrays()
    again = G0Basis.from_arrays(arrays, attributes)
    assert again.labels == basis.labels and again.imap == attributes['imap']
    np.testing.assert_array_equal(again.mixer_columns(weighted=True), basis.mixer_columns(weighted=True))


def test_check_layout(basis):
    assert not check_layout(basis, imap=basis.imap, n_sites=3, nspin=2, mesh_sizes=[N_MESH] * 3)
    assert not check_layout(basis, ns_sizes=[N_MESH - K_NS] * 3, lmax=2, ins=1)
    problems = check_layout(basis, imap=basis.imap + 1, nspin=1, mesh_sizes=[N_MESH, N_MESH, 11])
    assert len(problems) == 3
    for kwargs in ({'ns_sizes': [N_MESH - K_NS, N_MESH - K_NS, 4]}, {'lmax': 3}, {'ins': 0}, {'n_sites': 4}):
        assert len(check_layout(basis, **kwargs)) == 1, kwargs


def test_check_response():
    assert check_response(np.diag([1.0, 2.0])) == 1.0
    assert check_response(np.diag([-1.0, 2.0])) < 0


def _measured(z, magnetic, nc=2, value=None):
    n = 2 * nc if magnetic else nc
    return {'z': z, 'magnetic': magnetic, 'response': np.full((n, n), float(z if value is None else value))}


def test_lookup_interpolates_linearly_between_the_nearest_neighbours():
    measured = [_measured(24, False), _measured(26, False), _measured(27, False), _measured(25, False)]
    response, channels, info = lookup_response(25, measured, magnetic=False, n_charge=2)
    # 25 itself is never used; 24 and 26 at equal weight
    assert info['neighbours'] == [(24, 0.5), (26, 0.5)] and channels == (0,)
    np.testing.assert_allclose(response, 25.0)
    _, _, info = lookup_response(23, measured, magnetic=False, n_charge=2)
    assert info['neighbours'] == [(24, 1.0)]  # nothing below within 2: the one above is copied
    response, _, info = lookup_response(28, [_measured(27, False)], magnetic=False, n_charge=2)
    assert info['neighbours'] == [(27, 1.0)]
    response, channels, info = lookup_response(40, measured, magnetic=False, n_charge=2)
    assert response is None and channels is None and 'no measured species' in info['reason']


def test_lookup_one_side_within_two():
    measured = [_measured(24, False), _measured(27, False)]
    _, _, info = lookup_response(25, measured, magnetic=False, n_charge=2)
    assert [z for z, _ in info['neighbours']] == [24, 27]
    assert [w for _, w in info['neighbours']] == pytest.approx([2 / 3, 1 / 3])
    _, _, info = lookup_response(28, [_measured(24, False), _measured(26, False)], magnetic=False, n_charge=2)
    assert info['neighbours'] == [(26, 1.0)]


def test_lookup_skips_failed_measurements():
    measured = [_measured(24, False), {**_measured(26, False), 'valid': False}, _measured(27, False)]
    _, _, info = lookup_response(25, measured, magnetic=False, n_charge=2)
    assert [z for z, _ in info['neighbours']] == [24, 27]


def test_lookup_refuses_duplicate_z():
    measured = [_measured(24, False), _measured(26, False), _measured(26, False, value=1.0)]
    with pytest.raises(ValueError, match=r'Z=\[26\]'):
        lookup_response(25, measured, magnetic=False, n_charge=2)
    measured[2]['valid'] = False  # a failed duplicate is skipped, not counted
    lookup_response(25, measured, magnetic=False, n_charge=2)


def test_lookup_magnetic_blocks_from_magnetic_neighbours_only():
    measured = [_measured(25, True, value=1.0), _measured(27, False, value=3.0)]
    response, channels, info = lookup_response(26, measured, magnetic=True, n_charge=2)
    assert channels == (0, 1) and not info['no_magnetic_neighbour']
    np.testing.assert_allclose(response[:2, :2], 2.0)  # charge from both
    np.testing.assert_allclose(response[2:, :], 1.0)  # magnetisation from the magnetic one, renormalised
    np.testing.assert_allclose(response[:2, 2:], 1.0)
    response, channels, info = lookup_response(28, [_measured(27, False)], magnetic=True, n_charge=2)
    assert channels == (0,) and info['no_magnetic_neighbour'] and response.shape == (2, 2)


def test_read_g0proj_and_secant_pairs():
    nvec = 3
    rng = np.random.default_rng(4)
    ev, er = rng.normal(size=(4, nvec)), rng.normal(size=(4, nvec))
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'out_g0proj'
        with open(path, 'wb') as handle:
            handle.write(struct.pack('<2i', 1, nvec))
            for it in range(4):
                handle.write(struct.pack('<2i', it + 1, 0 if it < 2 else 5))
                handle.write(struct.pack('<2d', 1e-3 / (it + 1), 2e-4 / (it + 1)))
                handle.write(ev[it].astype('<f8').tobytes() + er[it].astype('<f8').tobytes())
        proj = read_g0proj(path)
        raw = path.read_bytes()
        with open(path, 'rb') as handle:
            for other in (read_g0proj(raw), read_g0proj(handle)):
                np.testing.assert_array_equal(other['er'], proj['er'])
        path.write_bytes(path.read_bytes()[:-1])
        with pytest.raises(ValueError, match='multiple'):
            read_g0proj(path)
    assert proj['iteration'].tolist() == [1, 2, 3, 4] and proj['imix'].tolist() == [0, 0, 5, 5]
    np.testing.assert_array_equal(proj['ev'], ev)
    np.testing.assert_allclose(proj['rms'][:, 0], 1e-3 / np.arange(1, 5))
    dv, dr = secant_pairs(proj)
    np.testing.assert_allclose(dv, np.diff(ev, axis=0))
    np.testing.assert_allclose(dr, np.diff(er, axis=0))


def _potential_block(irws, irns, ncore):
    """One site's and spin's header in a KKR potential file, as KKRhost and KKRimp write it."""
    core = [f'  {l}  -1.0' for l in range(ncore)]
    return [
        '  Cu  POTENTIAL             exc: Vosko,Wilk,Nusair', '  0.0  1.0  6.8', '  29.0', '  2.6  0.7  0.0',
        f'  {irws}', '  0.025  1.0e-4', f'  {ncore}  1'
    ] + core + [f'  {irws}  {irns}  25  1', '  1.0  2.0']


def test_read_potential_layout():
    lines = []
    for irws, irns, ncore in ((484, 199, 7), (484, 199, 7), (450, 180, 5), (450, 180, 5)):
        lines += _potential_block(irws, irns, ncore)
    assert read_potential_layout(lines, nspin=2) == ([484, 450], [199, 180])
    assert read_potential_layout('\n'.join(lines), nspin=1) == ([484, 484, 450, 450], [199, 199, 180, 180])
    with pytest.raises(ValueError, match='NSPIN'):
        read_potential_layout(lines[:-len(_potential_block(450, 180, 5))], nspin=2)
    with pytest.raises(ValueError, match='disagree'):
        read_potential_layout(_potential_block(484, 199, 7) + _potential_block(484, 198, 7), nspin=2)
    spherical = _potential_block(484, 199, 7)
    spherical[-2] = '  -0.1234567890123D+02  -0.1234567890123D+02  -0.1234567890123D+02  -0.1234567890123D+02'
    with pytest.raises(ValueError, match='spherical potential file'):
        read_potential_layout(spherical, nspin=1)


def test_kkrimp_g0_keys():
    """G0FILE, G0STRAIGHT and G0ANDERSON are KKRimp keys and written to config.cfg"""
    p = kkrparams(params_type='kkrimp', G0FILE='G0FILE', G0STRAIGHT=1, G0ANDERSON=0)
    with tempfile.TemporaryDirectory('w') as td:
        p.fill_keywords_to_inputfile(output=Path(td) / 'config.cfg')
        lines = (Path(td) / 'config.cfg').read_text(encoding='utf-8').splitlines()
    got = {line.split('=')[0]: line.split('=')[1].strip() for line in lines if line.startswith('G0')}
    assert got == {'G0FILE': 'G0FILE', 'G0STRAIGHT': '1', 'G0ANDERSON': '0'}
