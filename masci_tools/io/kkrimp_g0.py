###############################################################################
# Copyright (c), Forschungszentrum Jülich GmbH, IAS-1/PGI-1, Germany.         #
#                All rights reserved.                                         #
# This file is part of the Masci-tools package.                               #
# (Material science tools)                                                    #
#                                                                             #
# The code is hosted on GitHub at https://github.com/judftteam/masci-tools.   #
# For further information on the license, see the LICENSE.txt file.           #
# For further information please visit http://judft.de/.                      #
#                                                                             #
###############################################################################
r"""
KKRimp's starting inverse Jacobian (``G0FILE``), on the Python side.

KKRimp (JuKKR ``develop`` since 3b0a821c) can start its mixer from a low-rank inverse Jacobian

.. math:: G_0 = \alpha P + \sum_k d_k e_k^{\mathsf T},

read from the file named by the config key ``G0FILE``; ``G0STRAIGHT`` and ``G0ANDERSON`` switch it on per
mixing phase. Here :math:`\alpha` is ``MIXFAC`` and :math:`P` is 1 on the charge channel and ``FCM`` on the
magnetisation channel. The vectors live in the layout of KKRimp's mixer vector (``MIXBROYDEN_SHIFT`` in
``mixbroyden.f90``): spin outer, then site, then the spherical channel on the whole radial mesh, then every
:math:`L = 2 \dots (2 l_\mathrm{max} + 1)^2` on the non-spherical part of the mesh only.

This module builds such a file from a response matrix :math:`E` measured in a small basis :math:`B`,

.. math:: G_0 = \alpha P (1 - \Pi_B) + B E^{-1} B^{\mathsf T} W,

so that inside the basis the step is the inverse response and outside it KKRimp's own scalar step. :math:`W` is
the weight of KKRimp's ``mixstr`` rms (the metric in which :math:`B` is orthonormal); Anderson's own inner product
is a different metric. The basis is stored compactly (:class:`G0Basis`): per site its mesh weights, per block
(site role, channel, :math:`l`) a few radial functions, per (role, :math:`l`) the angular combinations on the
role's sites.

Contents:

- :func:`write_g0file`, :func:`read_g0file`: the ``G0FILE`` format (version 1).
- :class:`G0Basis`: the compact basis, its mixer layout and its conversion to and from flat arrays.
- :func:`g0_vectors`: :math:`d_k, e_k` for a given ``MIXFAC`` and ``FCM``.
- :func:`lookup_response`: a response matrix interpolated in atomic number from measured neighbours.
- :func:`check_response`, :func:`check_layout`: the guards to run before KKRimp sees a file;
  :func:`read_potential_layout` reads the mesh sizes they compare from a KKR potential file.
- :func:`read_g0proj`: KKRimp's per-iteration projections onto the operator's basis (``out_g0proj``);
  :func:`secant_pairs`: the secant pairs of consecutive iterations from them.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

G0_VERSION = 1
G0PROJ_VERSION = 1
CHARGE, MAGNETISATION = 0, 1

__all__ = [
    'G0_VERSION', 'G0PROJ_VERSION', 'G0Basis', 'write_g0file', 'read_g0file', 'g0_vectors', 'lookup_response',
    'check_response', 'check_layout', 'read_potential_layout', 'read_g0proj', 'secant_pairs'
]


# --------------------------------------------------------------------------------------------- file formats
def write_g0file(path, d, e):
    """Write a ``G0FILE``: header ``int32`` version, ``imap``, ``nvec``, then ``nvec`` pairs of ``float64``
    vectors :math:`d_k, e_k` of length ``imap``, little-endian.

    :param path: file name or binary file handle
    :param d: array of shape ``(nvec, imap)``
    :param e: array of shape ``(nvec, imap)``
    """
    d, e = np.atleast_2d(d), np.atleast_2d(e)
    if d.shape != e.shape:
        raise ValueError(f'd and e differ in shape: {d.shape} and {e.shape}')
    nvec, imap = d.shape
    if hasattr(path, 'write'):
        _write_g0(path, d, e, imap, nvec)
    else:
        with open(path, 'wb') as handle:
            _write_g0(handle, d, e, imap, nvec)


def _write_g0(handle, d, e, imap, nvec):
    handle.write(struct.pack('<3i', G0_VERSION, imap, nvec))
    for dk, ek in zip(d, e):
        handle.write(np.ascontiguousarray(dk, '<f8').tobytes())
        handle.write(np.ascontiguousarray(ek, '<f8').tobytes())


def read_g0file(path):
    """Read a ``G0FILE``. Returns ``(d, e)``, each of shape ``(nvec, imap)``.

    :param path: file name, binary file handle or the file's bytes
    """
    raw = _read_bytes(path)
    if len(raw) < 12:
        raise ValueError(f'G0FILE holds {len(raw)} bytes, shorter than its 12-byte header')
    version, imap, nvec = struct.unpack('<3i', raw[:12])
    if version != G0_VERSION:
        raise ValueError(f'G0FILE version {version}, expected {G0_VERSION}')
    if imap < 0 or nvec < 0:
        raise ValueError(f'G0FILE header has imap {imap}, nvec {nvec}')
    if len(raw) != 12 + 16 * imap * nvec:
        raise ValueError(f'G0FILE holds {len(raw)} bytes, the header implies {12 + 16 * imap * nvec}')
    x = np.frombuffer(raw[12:], '<f8').reshape(nvec, 2, imap)
    return x[:, 0].copy(), x[:, 1].copy()


def _read_bytes(source):
    """The bytes of ``source``: bytes as they are, a binary file handle read, otherwise a file name."""
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    if hasattr(source, 'read'):
        return source.read()
    return Path(source).read_bytes()


def read_g0proj(source):
    """Read ``out_g0proj``, KKRimp's per-iteration projections onto the ``G0FILE`` vectors.

    Format (version 1, little-endian stream, written by rank 0 when ``G0FILE`` is set; JuKKR issue 163): header
    ``int32`` version, ``nvec``; then one record per iteration: ``int32`` iteration, ``int32`` ``IMIX`` of that
    iteration, ``float64`` rms of the charge and of the magnetisation channel as KKRimp logs them, ``nvec`` ``float64``
    :math:`e_k \\cdot V_\\mathrm{in}` and ``nvec`` ``float64`` :math:`e_k \\cdot R`, with :math:`R` the raw residual in the
    mixer layout. With :math:`e_k = W b_k` these are the basis coordinates of the iteration's input potential and
    residual in the metric :math:`W`.

    :param source: file name, binary file handle or the file's bytes
    :returns: dict with ``iteration`` and ``imix`` (``int`` arrays of length n), ``rms`` (shape ``(n, 2)``), ``ev``
        and ``er`` (shape ``(n, nvec)``)
    """
    raw = _read_bytes(source)
    if len(raw) < 8:
        raise ValueError(f'out_g0proj holds {len(raw)} bytes, shorter than its 8-byte header')
    version, nvec = struct.unpack('<2i', raw[:8])
    if version != G0PROJ_VERSION:
        raise ValueError(f'out_g0proj version {version}, expected {G0PROJ_VERSION}')
    if nvec < 0:
        raise ValueError(f'out_g0proj header has nvec {nvec}')
    rec = 24 + 16 * nvec
    body = raw[8:]
    if len(body) % rec:
        raise ValueError(f'out_g0proj: {len(body)} bytes of records is not a multiple of {rec}')
    dtype = np.dtype([('iteration', '<i4'), ('imix', '<i4'), ('rms', '<f8', (2,)), ('ev', '<f8', (nvec,)),
                      ('er', '<f8', (nvec,))])
    arr = np.frombuffer(body, dtype)
    return {name: arr[name].copy() for name in dtype.names}


def secant_pairs(proj):
    """Secant pairs of consecutive iterations from :func:`read_g0proj`: ``(dv, dr)`` of shape ``(n - 1, nvec)``,
    the basis coordinates of :math:`\\Delta V` and :math:`\\Delta R` in the metric :math:`W`."""
    return np.diff(proj['ev'], axis=0), np.diff(proj['er'], axis=0)


# --------------------------------------------------------------------------------------------- the basis
def _lm_list(lmax):
    """:math:`(l, m)` in KKR's combined order :math:`L = l(l+1) + m + 1`, up to :math:`l = 2 l_\\mathrm{max}`."""
    return [(l, m) for l in range(2 * lmax + 1) for m in range(-l, l + 1)]


@dataclass(eq=False)
class G0Basis:
    """A compact basis of potential shapes on one impurity cluster, and KKRimp's mixer layout on that cluster.

    Per site (in the order of ``kkrflex_atominfo``):

    - ``roles``: the site's role, e.g. ``'imp'``, ``'sh1'``, ``'sh2'``;
    - ``weights``: KKRimp's ``mixstr`` rms weight on the site's full radial mesh,
      :math:`w_k = 2 (1 + k \\bmod 2)\\, r_k^2\\, \\mathrm{d}r/\\mathrm{d}k` (k from 1);
    - ``k_ns``: the 0-based mesh index where the non-spherical channels start (mesh size minus the number of
      non-spherical points);
    - ``r_max``: the site's outermost mesh radius.

    Per block:

    - ``radial[(role, c, l)]``: shape ``(n_seg, K)``, radial functions on the block's mesh support (the full mesh
      for :math:`l = 0`, the points from ``k_ns`` on otherwise), in the metric coordinates
      :math:`x = \\sqrt{W}\\, V`;
    - ``angular[(role, l)]``: shape ``(n_sites_of_role * (2l + 1), n_sym)``, orthonormal combinations of the
      role's sites and :math:`m`, sites in ``roles`` order.

    ``blocks`` fixes the column order: for each channel in ``channels``, for each ``(role, l)`` in ``blocks``, for
    each combination, for each radial function. ``nspin`` and ``lmax`` describe the run's mixer vector (``INS`` > 0
    is assumed; ``lmax`` is the potential's :math:`l_\\mathrm{max}`, whose channels reach :math:`2 l_\\mathrm{max}`).
    Only ``nspin = 2`` is supported: the charge and magnetisation mapping and the dual's factor 1/2 sum two spin
    segments.
    """
    roles: list
    weights: list
    k_ns: list
    r_max: list
    radial: dict
    angular: dict
    blocks: list
    channels: tuple = (CHARGE, MAGNETISATION)
    nspin: int = 2
    lmax: int = 2
    labels: list = field(init=False)

    def __post_init__(self):
        self.weights = [np.asarray(w, float) for w in self.weights]
        self.k_ns = [int(k) for k in self.k_ns]
        self.r_max = [float(r) for r in self.r_max]
        self.blocks = [tuple(b) for b in self.blocks]
        self.channels = tuple(int(c) for c in self.channels)
        if int(self.nspin) != 2:
            raise ValueError(f'nspin {self.nspin}: only NSPIN=2 is supported')
        l_top = 2 * self.lmax if self.lmax > 1 else 0  # KKRimp mixes non-spherical channels only for LMAX > 1
        wrong = [b for b in self.blocks if not 0 <= b[1] <= l_top]
        if wrong:
            raise ValueError(f'blocks {wrong} do not fit lmax {self.lmax}: the mixer has l from 0 to {l_top}')
        nrad = {u.shape[1] for u in self.radial.values()}
        if len(nrad) != 1:
            raise ValueError(f'every block needs the same number of radial functions, found {sorted(nrad)}')
        self.n_radial = nrad.pop()
        self.labels = [(role, c, l, j, k)
                       for c in self.channels
                       for role, l in self.blocks
                       for j in range(self.angular[(role, l)].shape[1])
                       for k in range(self.n_radial)]

    # ---- sizes and layout
    @property
    def n_sites(self):
        return len(self.roles)

    def n_columns(self, channels=None):
        """Number of basis vectors on ``channels`` (default: all of the basis)."""
        channels = self.channels if channels is None else channels
        return sum(1 for lab in self.labels if lab[1] in channels)

    def column_index(self, channels):
        """Indices of the basis vectors on ``channels``, in column order."""
        return np.array([i for i, lab in enumerate(self.labels) if lab[1] in channels], int)

    def mixer_segments(self):
        """``[(spin, site, (l, m), start, stop)]``: where each channel sits in KKRimp's mixer vector."""
        out, i = [], 0
        lms = _lm_list(self.lmax)
        for s in range(self.nspin):
            for a, w in enumerate(self.weights):
                n = len(w)
                out.append((s, a, (0, 0), i, i + n))
                i += n
                if self.lmax > 1:
                    n_ns = n - self.k_ns[a] + 1
                    for lm in lms[1:]:
                        out.append((s, a, lm, i, i + n_ns))
                        i += n_ns
        return out

    @property
    def imap(self):
        """The length of KKRimp's mixer vector on this cluster."""
        return self.mixer_segments()[-1][4]

    def sqrt_weight(self, site, l):
        """:math:`\\sqrt{W}` on the site's support of channel :math:`l` (the full mesh for :math:`l = 0`)."""
        v = self.weights[site] / self.r_max[site]**3
        if l > 0:
            v = v[self.k_ns[site]:] / (4 * np.pi)
        return np.sqrt(v)

    def mixer_columns(self, weighted):
        """Every basis vector in the mixer layout, shape ``(n_columns, imap)``.

        Unweighted (``weighted=False``): the potential shape :math:`V = x / \\sqrt{W}` of each vector, spin up
        :math:`V_+ + V_-` and spin down :math:`V_+ - V_-`. Weighted: the dual :math:`W b / 2` mapped the same way,
        so that its dot product with any mixer-layout vector :math:`R` is the basis coordinate :math:`b^{\\mathsf T}
        x(R)` with :math:`x(R) = \\sqrt{W} (R_\\uparrow \\pm R_\\downarrow)/2`.
        """
        seg = {(s, a, lm): (i0, i1) for s, a, lm, i0, i1 in self.mixer_segments()}
        sites_of = {role: [a for a, r in enumerate(self.roles) if r == role] for role, _ in self.blocks}
        out = np.zeros((len(self.labels), self.imap))
        for col, (role, c, l, j, k) in enumerate(self.labels):
            u = self.radial[(role, c, l)][:, k]
            a_mat = self.angular[(role, l)]
            for si, site in enumerate(sites_of[role]):
                s = self.sqrt_weight(site, l)
                if len(s) != len(u):
                    raise ValueError(f'block {(role, c, l)}: {len(u)} radial points, site {site} has {len(s)}')
                if weighted:
                    curve = 0.5 * u * s
                else:
                    curve = np.divide(u, s, out=np.zeros_like(u), where=s > 0)
                for mi, m in enumerate(range(-l, l + 1)):
                    coef = a_mat[si * (2 * l + 1) + mi, j]
                    if coef == 0.0:
                        continue
                    for spin in range(self.nspin):
                        sign = -1.0 if (c == MAGNETISATION and spin == 1) else 1.0
                        i0, i1 = seg[(spin, site, (l, m))]
                        # the mixer's non-spherical segment starts one point before k_ns, where the curve is 0
                        out[col, i1 - len(curve):i1] += sign * coef * curve
        return out

    # ---- storage
    def to_arrays(self):
        """``(arrays, attributes)``: flat numpy arrays and JSON-serialisable attributes, e.g. for an AiiDA
        ``ArrayData`` (arrays) and its attributes; :meth:`from_arrays` inverts it."""
        arrays = {f'weights_{a}': w for a, w in enumerate(self.weights)}
        arrays.update({f'radial_{role}_{c}_{l}': u for (role, c, l), u in self.radial.items()})
        arrays.update({f'angular_{role}_{l}': m for (role, l), m in self.angular.items()})
        attributes = {
            'roles': list(self.roles),
            'k_ns': list(self.k_ns),
            'r_max': list(self.r_max),
            'blocks': [list(b) for b in self.blocks],
            'channels': list(self.channels),
            'nspin': self.nspin,
            'lmax': self.lmax,
            'n_radial': self.n_radial,
            'imap': self.imap,
            'n_columns': len(self.labels),
        }
        return arrays, attributes

    @classmethod
    def from_arrays(cls, arrays, attributes):
        """Inverse of :meth:`to_arrays`."""
        radial, angular = {}, {}
        for name, value in arrays.items():
            if name.startswith('radial_'):
                role, c, l = name[len('radial_'):].rsplit('_', 2)
                radial[(role, int(c), int(l))] = np.asarray(value, float)
            elif name.startswith('angular_'):
                role, l = name[len('angular_'):].rsplit('_', 1)
                angular[(role, int(l))] = np.asarray(value, float)
        weights = [np.asarray(arrays[f'weights_{a}'], float) for a in range(len(attributes['roles']))]
        return cls(roles=list(attributes['roles']),
                   weights=weights,
                   k_ns=attributes['k_ns'],
                   r_max=attributes['r_max'],
                   radial=radial,
                   angular=angular,
                   blocks=[(r, int(l)) for r, l in attributes['blocks']],
                   channels=tuple(attributes['channels']),
                   nspin=int(attributes['nspin']),
                   lmax=int(attributes['lmax']))


# --------------------------------------------------------------------------------------------- the operator
def g0_vectors(basis, response, mixfac, fcm, channels=None):
    """:math:`d_k, e_k` of :math:`G_0 = \\alpha P (1 - \\Pi_B) + B E^{-1} B^{\\mathsf T} W` in KKRimp's mixer
    layout, for one calculation's ``MIXFAC`` and ``FCM``.

    :param basis: :class:`G0Basis`
    :param response: :math:`E` on the basis vectors of ``channels``, shape ``(n, n)``
    :param mixfac: the calculation's ``MIXFAC``
    :param fcm: the calculation's ``FCM``
    :param channels: the channels :math:`E` is given on (default: the basis's). Outside them :math:`G_0` is
        KKRimp's scalar step, which is how a magnetic system without a measured magnetic neighbour is run.
    :returns: ``(d, e)``, each of shape ``(n, imap)``
    """
    channels = basis.channels if channels is None else tuple(channels)
    idx = basis.column_index(channels)
    response = np.asarray(response, float)
    if response.shape != (len(idx), len(idx)):
        raise ValueError(f'response has shape {response.shape}, the basis has {len(idx)} vectors on {channels}')
    unweighted = basis.mixer_columns(weighted=False)[idx]
    dual = basis.mixer_columns(weighted=True)[idx]
    alpha_p = np.array([mixfac * (fcm if basis.labels[i][1] == MAGNETISATION else 1.0) for i in idx])
    inv = np.linalg.inv(response)
    d = inv.T @ unweighted - alpha_p[:, None] * unweighted
    return d, dual


def check_response(response):
    """The smallest real part of an eigenvalue of ``response``; a :math:`G_0` built from a matrix where it is not
    positive could step away from the solution, so such a matrix is not to be used."""
    return float(np.linalg.eigvals(np.asarray(response, float)).real.min())


def check_layout(basis, *, imap=None, n_sites=None, nspin=None, mesh_sizes=None, ns_sizes=None, lmax=None, ins=None):
    """Problems that would make KKRimp stop on a ``G0FILE`` built from ``basis`` (an empty list when none).

    KKRimp stops on a ``G0FILE`` whose length disagrees with its own mixer vector, and a stop on one MPI rank can
    leave the others waiting, so every given property of the run is compared before the file is written.

    :param imap: length of the run's mixer vector, if known
    :param n_sites: number of impurity-cluster sites
    :param nspin: the run's ``NSPIN``
    :param mesh_sizes: per site, the number of radial mesh points
    :param ns_sizes: per site, the number of mesh points carrying non-spherical channels
    :param lmax: the run's ``LMAX``
    :param ins: the run's ``INS``; the basis assumes non-spherical potentials (``INS`` > 0)
    """
    problems = []
    if imap is not None and int(imap) != basis.imap:
        problems.append(f'imap: run {imap}, basis {basis.imap}')
    if n_sites is not None and int(n_sites) != basis.n_sites:
        problems.append(f'sites: run {n_sites}, basis {basis.n_sites}')
    if nspin is not None and int(nspin) != basis.nspin:
        problems.append(f'NSPIN: run {nspin}, basis {basis.nspin}')
    if mesh_sizes is not None:
        sizes = [len(w) for w in basis.weights]
        if list(map(int, mesh_sizes)) != sizes:
            problems.append(f'radial mesh sizes: run {list(mesh_sizes)}, basis {sizes}')
    if ns_sizes is not None:
        sizes = [len(w) - k for w, k in zip(basis.weights, basis.k_ns)]
        if list(map(int, ns_sizes)) != sizes:
            problems.append(f'non-spherical mesh sizes: run {list(ns_sizes)}, basis {sizes}')
    if lmax is not None and int(lmax) != basis.lmax:
        problems.append(f'LMAX: run {lmax}, basis {basis.lmax}')
    if ins is not None and int(ins) <= 0:
        problems.append(f'INS: run {ins}, the basis needs non-spherical potentials')
    return problems


def read_potential_layout(lines, nspin):
    """Per site ``(mesh_size, ns_size)`` of a KKR potential file, the sizes :func:`check_layout` compares.

    Each block (one per site and spin, spin inner) starts on the line holding ``exc:``; its fifth line holds the mesh
    size ``IRWS``, its seventh ``NCORE``, and the line after the ``NCORE`` core-state lines ``IRWS IRNS LMPOT ISAVE``,
    where ``IRNS`` is the number of mesh points carrying non-spherical channels.

    :param lines: the file's lines (or its text)
    :param nspin: the run's ``NSPIN``; the spin blocks of a site must agree
    :returns: ``(mesh_sizes, ns_sizes)``, one entry per site
    """
    # ponytail: reads only the sizes the guard needs; once masci-tools has a full KKR potential-file parser,
    # this function becomes a call into it
    if isinstance(lines, str):
        lines = lines.splitlines()
    starts = [i for i, line in enumerate(lines) if 'exc:' in line]
    blocks = []
    for i in starts:
        irws = int(lines[i + 4].split()[0])
        ncore = int(lines[i + 6].split()[0])
        tokens = lines[i + 7 + ncore].split()
        if len(tokens) != 4 or not all(t.lstrip('-').isdigit() for t in tokens):
            raise ValueError(f'potential block at line {i + 1}: no IRWS IRNS LMPOT ISAVE line after the core states, '
                             'a spherical potential file (INS=0)? The basis needs non-spherical potentials')
        if int(tokens[0]) != irws:
            raise ValueError(
                f'potential block at line {i + 1}: IRWS {irws} in the header, {tokens[0]} after the core states')
        blocks.append((irws, int(tokens[1])))
    if not blocks or len(blocks) % nspin:
        raise ValueError(f'{len(blocks)} potential blocks do not split into NSPIN={nspin} per site')
    sites = [blocks[k:k + nspin] for k in range(0, len(blocks), nspin)]
    for a, spins in enumerate(sites):
        if len(set(spins)) != 1:
            raise ValueError(f'site {a}: the spin blocks disagree in mesh size, {spins}')
    return [s[0][0] for s in sites], [s[0][1] for s in sites]


def lookup_response(z, measured, magnetic, n_charge, max_distance=2):
    """A response matrix for atomic number ``z``, interpolated linearly in :math:`Z` from measured neighbours.

    The neighbours are the nearest measured species below and above within ``max_distance``, never ``z`` itself;
    with only one of them its matrix is copied. The charge block comes from all neighbours. For a magnetic system,
    the magnetisation and cross blocks come from the magnetic neighbours only, their weights renormalised; with no
    magnetic neighbour the operator is given on the charge channel only (see :func:`g0_vectors`).

    :param z: atomic number of the impurity
    :param measured: list of dicts with ``z``, ``response`` (shape ``(n_charge, n_charge)`` for a non-magnetic and
        ``(2 n_charge, 2 n_charge)`` for a magnetic system, charge vectors first), ``magnetic`` and optionally
        ``valid``; an entry with ``valid`` false (its probes failed a check) is skipped, so the next measured species
        within ``max_distance`` takes its place
    :param magnetic: whether the impurity's run is magnetic
    :param n_charge: number of charge-channel basis vectors
    :returns: ``(response, channels, info)``; ``response`` is ``None`` when no neighbour is in range
    """
    used = [m for m in measured if int(m['z']) != int(z) and m.get('valid', True)]
    pool = {int(m['z']): m for m in used}
    if len(pool) != len(used):
        dup = sorted({int(m['z']) for m in used if sum(int(o['z']) == int(m['z']) for o in used) > 1})
        raise ValueError(f'more than one valid measured response for Z={dup}')
    lo = max((k for k in pool if z - max_distance <= k < z), default=None)
    hi = min((k for k in pool if z < k <= z + max_distance), default=None)
    if lo is not None and hi is not None:
        w = (z - lo) / (hi - lo)
        nb = [(pool[lo], 1.0 - w), (pool[hi], w)]
    else:
        nb = [(pool[k], 1.0) for k in (lo, hi) if k is not None]
    info = {'neighbours': [(int(m['z']), float(wt)) for m, wt in nb], 'no_magnetic_neighbour': False}
    if not nb:
        info['reason'] = f'no measured species within {max_distance} of Z={z}'
        return None, None, info
    nc = int(n_charge)
    charge = sum(wt * np.asarray(m['response'], float)[:nc, :nc] for m, wt in nb)
    if not magnetic:
        return charge, (CHARGE,), info
    mag = [(m, wt) for m, wt in nb if m['magnetic']]
    if not mag:
        info['no_magnetic_neighbour'] = True
        return charge, (CHARGE,), info
    total = sum(wt for _, wt in mag)
    block = sum(wt / total * np.asarray(m['response'], float) for m, wt in mag)
    response = block.copy()
    response[:nc, :nc] = charge
    return response, (CHARGE, MAGNETISATION), info
