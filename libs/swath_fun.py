"""General swath data handling functions for NOAA / MAC echosounder assessment tools"""

from . import parseEM
import struct
import numpy as np
from copy import deepcopy
import sys
import os
import pickle
import datetime
import hashlib
import importlib.util
# Import kmall from the same directory
from .kmall import kmall, _KMALL_MIN_DGRAM_SIZE
import utm
from .parse_guard import (
	ParseGuardError,
	begin_file_parse,
	check_cancel,
	validate_all_dg_len,
	record_resync_error,
	validate_kmall_mrz_counts,
	MAX_KMALL_TX_SECTORS,
)

# Cached GSFREADER / SWATH_BATHYMETRY from bundled mbtoolkit (pure-Python pygsf)
_GSF_READER_CLS = None
_GSF_SWATH_ID = None
_GSF_AVAILABLE = None  # None = not checked yet; True/False after probe
_GSF_READER_BASE_DIR = None
_MBTOOLKIT_URL = 'https://github.com/oceanmapping/mbtoolkit'

_KMALL_SOUNDING_FORMAT = "1H8B1H6f2H18f4H"
_KMALL_SOUNDING_STRUCT = struct.Struct(_KMALL_SOUNDING_FORMAT)
_KMALL_SOUNDING_SIZE = _KMALL_SOUNDING_STRUCT.size
_KMALL_SOUNDING_DET_TYPE_OFFSET = 3
_KMALL_SOUNDING_DET_METHOD_OFFSET = 4
# Packed MRZ sounding: 18 floats start after 1H8B1H6f2H; z is float 14, y is float 15 (+Y stbd).
_KMALL_SOUNDING_Y_OFFSET = struct.calcsize('=1H8B1H6f2H') + 15 * 4


def kmall_sounding_valid_mask(det_types, det_methods=None):
	"""True for normal KMALL detections with an amplitude or phase pick.

	detectionType: 0=normal, 1=extra, 2=rejected
	detectionMethod: 0=no valid detection, 1=amplitude, 2=phase

	If det_methods is missing or the wrong length, only detectionType is applied
	(legacy PKLs that did not store the method field).
	"""
	det_types = np.asarray(det_types)
	if det_types.size == 0:
		return np.zeros(0, dtype=bool)
	valid = det_types == 0
	if det_methods is None:
		return valid
	methods = np.asarray(det_methods)
	if methods.size != det_types.size:
		return valid
	return np.logical_and(valid, methods > 0)


def outermost_valid_indices(valid):
	"""Port and stbd indices of outermost True values, or (None, None) if none."""
	valid = np.asarray(valid, dtype=bool)
	if valid.size == 0:
		return None, None
	idx = np.flatnonzero(valid)
	if idx.size == 0:
		return None, None
	return int(idx[0]), int(idx[-1])


def outermost_valid_by_across(valid, y):
	"""Port/stbd indices of valid soundings with min/max across-track y (+Y starboard)."""
	valid = np.asarray(valid, dtype=bool)
	y = np.asarray(y, dtype=float)
	if valid.size == 0 or y.size != valid.size:
		return None, None
	idx = np.flatnonzero(valid & np.isfinite(y))
	if idx.size == 0:
		return None, None
	y_ok = y[idx]
	return int(idx[int(np.argmin(y_ok))]), int(idx[int(np.argmax(y_ok))])


_KMALL_INDEX_SUFFIX = '.swathcov.idx'


def _normalized_index_dir(index_dir):
	if not index_dir:
		return None
	index_dir = os.path.expanduser(str(index_dir)).strip()
	return index_dir or None


def kmall_index_sidecar_path(filename):
	"""Index path next to the KMALL source (legacy sidecar)."""
	return filename + _KMALL_INDEX_SUFFIX


def kmall_index_alt_path(filename, index_dir):
	"""Index path in a custom directory, unique per source path."""
	abs_path = os.path.normcase(os.path.abspath(filename))
	path_hash = hashlib.md5(abs_path.encode('utf-8')).hexdigest()[:12]
	return os.path.join(index_dir, os.path.basename(filename) + '.' + path_hash + _KMALL_INDEX_SUFFIX)


def kmall_index_cache_path(filename, index_dir=None):
	"""Preferred KMALL index path: custom directory if set, otherwise sidecar."""
	index_dir = _normalized_index_dir(index_dir)
	if index_dir:
		return kmall_index_alt_path(filename, index_dir)
	return kmall_index_sidecar_path(filename)


def kmall_index_cache_candidates(filename, index_dir=None):
	"""Preferred index path first, then sidecar so older files can still be read."""
	candidates = []
	preferred = kmall_index_cache_path(filename, index_dir=index_dir)
	candidates.append(preferred)
	sidecar = kmall_index_sidecar_path(filename)
	if os.path.normcase(os.path.abspath(sidecar)) != os.path.normcase(os.path.abspath(preferred)):
		candidates.append(sidecar)
	return candidates


def remove_kmall_index_cache(filename, index_dir=None):
	"""Remove KMALL index files (custom directory and/or sidecar) if they exist."""
	for cache_path in kmall_index_cache_candidates(filename, index_dir=index_dir):
		try:
			if os.path.exists(cache_path):
				os.remove(cache_path)
		except OSError:
			pass


def readALLswath(self, filename, print_updates=False, parse_outermost_only=False, parse_params_only=False):
	# parse .all swath data and relevant parameters for:
	# 1. coverage (outermost soundings only)
	# 2. accuracy assessment (full swath)
	# 3. runtime and installation parameters only (parameter tracking, no swath data)
	# note that position is returned for all cases
	# note that acquisition parameters and raw range and angle data are copied to the ping data/time, and are not stored
	# separately for these purposes (this is slower/larger, but simpler for sorting in coverage or accuracy testing)
	# likewise, if params only are parsed, the most recent RTP or IP data are copied to the next valid ping time (and
	# ensuing XYZ datagrams are skipped until another param datagram is found; no swath data are parsed or stored)
	print("\nParsing file:", filename)
	begin_file_parse()
	f = open(filename, 'rb')
	raw = f.read()
	len_raw = len(raw)
	f.close()

	# initialize data dict with remaining datagram fields
	data = {'fname': filename, 'XYZ': {}, 'RTP': {}, 'RRA': {}, 'IP': {}, 'POS': {}}

	# dicts of 'new' and 'as parsed' names for runtime and installation params (for downstream sorting/plotting steps)
	rtp_fields = {'MODE': 'MODE',
				  'MAX_PORT_M': 'MAX_PORT_SWATH', 'MAX_STBD_M': 'MAX_STBD_SWATH',
				  'MAX_PORT_DEG': 'MAX_PORT_COV', 'MAX_STBD_DEG': 'MAX_STBD_COV'}

	ip_fields = {'TX_X_M': 'S1X', 'TX_Y_M': 'S1Y', 'TX_Z_M': 'S1Z',
				 'TX_R_DEG': 'S1R', 'TX_P_DEG': 'S1P', 'TX_H_DEG': 'S1H',
				 'RX_X_M': 'S2X', 'RX_Y_M': 'S2Y', 'RX_Z_M': 'S2Z',
				 'RX_R_DEG': 'S2R', 'RX_P_DEG': 'S2P', 'RX_H_DEG': 'S2H',
				 'WL_Z_M': 'WLZ'}

	# Declare counters for dg starting byte counter and dg processing counter
	dg_start = 0  # datagram (starting with STX = 2) starts at byte 4
	parse_prog_old = -1
	loop_num = 0
	last_dg_start = 0  # store number of bytes since last XYZ88 datagram
	skip_xyz = parse_params_only
	resync_errors = 0

	# Assign and parse datagram
	# while dg_start <= len_raw:  # and dg_count < 10:
	while True:
		loop_num = loop_num + 1
		check_cancel(loop_num)

		# print progress update
		parse_prog = round(10 * dg_start / len_raw) if len_raw else 10
		if parse_prog > parse_prog_old:
			print("%s%%" % (parse_prog * 10) + ('\n' if parse_prog == 10 else ''), end=" ", flush=True)
			parse_prog_old = parse_prog

		if dg_start + 4 >= len_raw:  # break if EOF
			break

		dg_len = struct.unpack('I', raw[dg_start:dg_start + 4])[0]  # get dg length (before start of dg at STX)

		# skip to next iteration if dg length is insufficient to check for STX, ID, and ETX, or dg end is beyond EOF
		if not validate_all_dg_len(dg_len, len_raw):
			dg_start = dg_start + 4
			resync_errors = record_resync_error(resync_errors, filename)
			continue

		dg_end = dg_start + 4 + dg_len

		if dg_end > len_raw:
			dg_start = dg_start + 4
			resync_errors = record_resync_error(resync_errors, filename)
			continue

		# if dg_end <= len_raw:  # try to read dg if len seems reasonable and not EOF
		dg = raw[dg_start + 4:dg_end]  # get STX, ID, and ETX
		dg_STX = dg[0]
		dg_ID = dg[1]
		dg_ETX = dg[-3]

		# continue unpacking only if STX and ETX are valid and dg_ID is Runtime Param or XYZ datagram
		if dg_STX == 2 and dg_ETX == 3:

			# print('found valid STX and ETX in loop number', loop_num)

			if dg_ID in [73, 82, 105]:
				if print_updates:
					print('-> found dg_ID = 73, 82, or 105 --> changing skip_xyz to FALSE')
				skip_xyz = False

			if dg_ID in [73, 105]:
				# print(len(data['IP_start'].keys()))
				data['IP'][len(data['IP'])] = parseEM.IP_dg(dg)

				# if dg_ID == 73:
				# 	update_log(self, 'Found TX Z offset = ' + str(data['IP'][len(data['IP']) - 1]['S1Z']) +
				# 			   ' m and Waterline offset = ' + str(data['IP'][len(data['IP']) - 1]['WLZ']) + ' m')

			# parse RRA 78 datagram to get RX beam angles
			if dg_ID == 78 and not parse_params_only:
				# FUTURE: MODIFY RRA PARSER WITH PARSE_OUTERMOST_ONLY OPTION TO SPEED UP
				if print_updates:
					print('parsing RRA datagram')
				data['RRA'][len(data['RRA'])] = parseEM.RRA_78_dg(dg)

			# parse POS 80 datagram
			if dg_ID == 80:
				data['POS'][len(data['POS'])] = parseEM.POS_dg(dg)

			# Parse RUNTIME PARAM datagram PYTHON 3
			if dg_ID == 82:
				data['RTP'][len(data['RTP'])] = parseEM.RTP_dg(dg)

			# Parse XYZ 88 datagram PYTHON 3
			if dg_ID == 88 and not skip_xyz:  # skip if not needed to store last param update

				XYZ_temp = parseEM.XYZ_dg(dg, parse_outermost_only=parse_outermost_only,
															   parse_ping_info_only=parse_params_only)

				if XYZ_temp != []:  # store only if valid soundings are found (parser returns empty otherwise)
					data['XYZ'][len(data['XYZ'])] = XYZ_temp

					# store most recent runtime and installation parameters for each ping
					n_data = len(data['XYZ'])
					n_rtp = len(data['RTP'])
					n_ip = len(data['IP'])
					for new, old in rtp_fields.items():  # store runtime params with new names for downstream use
						data['XYZ'][n_data-1][new] = data['RTP'][n_rtp-1][old]

					for new, old in ip_fields.items():  # store installation params with new names for downstream use
						data['XYZ'][n_data-1][new] = data['IP'][n_ip-1][old]

					# soundings referenced to Z of TX array, X and Y of active positioning system;
					# store active positioning system offsets
					# print('APS number =', data['IP'][len(data['IP']) - 1]['APS'])
					APS_num = int(data['IP'][len(data['IP'])-1]['APS']+1)  # act pos num (0-2): dg field P#Y (1-3)
					data['XYZ'][len(data['XYZ'])-1]['APS_NUM'] = APS_num
					data['XYZ'][len(data['XYZ'])-1]['APS_X_M'] = data['IP'][len(data['IP'])-1]['P' + str(APS_num) + 'X']
					data['XYZ'][len(data['XYZ'])-1]['APS_Y_M'] = data['IP'][len(data['IP'])-1]['P' + str(APS_num) + 'Y']
					data['XYZ'][len(data['XYZ'])-1]['APS_Z_M'] = data['IP'][len(data['IP'])-1]['P' + str(APS_num) + 'Z']

					# store bytes since last ping
					data['XYZ'][len(data['XYZ']) - 1]['BYTES_FROM_LAST_PING'] = dg_start - last_dg_start
					last_dg_start = dg_start  # update ping byte gap tracker

				if print_updates:
					print('XYZ update ', len(data['XYZ']), 'swath limits (port/stbd):',
						  data['XYZ'][len(data['XYZ']) - 1]['MAX_PORT_DEG'], '/',
						  data['XYZ'][len(data['XYZ']) - 1]['MAX_STBD_DEG'], 'deg and',
						  data['XYZ'][len(data['XYZ']) - 1]['MAX_PORT_M'], '/',
						  data['XYZ'][len(data['XYZ']) - 1]['MAX_STBD_M'], 'meters')

				if parse_params_only:  # reset to skip upcoming XYZ datagrams until after another params datagram
					if print_updates:
						print('---> resetting skip_xyz to TRUE after parsing XYZ')
					skip_xyz = True

			# if there was a valid STX and ETX, jump to end of dg and continue on next iteration
			dg_start = dg_start + dg_len + 4
			continue

		# if no condition was met to read and jump ahead not valid, move ahead by 1 and continue search
		# (will start read dg_len at -4 on next loop)
		dg_start = dg_start + 1
		resync_errors = record_resync_error(resync_errors, filename)
	# print('STX or ETX not valid, moving ahead by 1 to new dg_start', dg_start)

	# loop through the XYZ and RRA data, store angles re RX array associated with each outermost sounding;
	# if parsing outermost soundings only, the number of RRA datagrams may exceed num of XYZ datagrams if some XYZ dg
	# did not have valid soundings (return []); check RRA PING_COUNTER against XYZ PING_COUNTER to make new RRA ping
	# index reference for copying RX angles in following loop

	if not parse_params_only:
		pXYZ = [data['XYZ'][p]['PING_COUNTER'] for p in range(len(data['XYZ']))]
		pRRA = [p for p in range(len(data['RRA'])) if data['RRA'][p]['PING_COUNTER'] in pXYZ]
		# print('pXYZ has len and =', len(pXYZ), pXYZ)
		# print('pRRA has len and =', len(pRRA), pRRA)

		for p in range(len(data['XYZ'])):
			# data['XYZ'][p]['RX_ANGLE_PORT'] = data['RRA'][p]['RX_ANGLE'][data['XYZ'][p]['RX_BEAM_IDX_PORT']]/100
			# data['XYZ'][p]['RX_ANGLE_STBD'] = data['RRA'][p]['RX_ANGLE'][data['XYZ'][p]['RX_BEAM_IDX_STBD']]/100

			# use reduced RRA ping reference indices to ensure same PING_COUNTER for XYZ and RRA dg
			if parse_outermost_only:
				data['XYZ'][p]['RX_ANGLE_PORT'] = data['RRA'][pRRA[p]]['RX_ANGLE'][data['XYZ'][p]['RX_BEAM_IDX_PORT']] / 100
				data['XYZ'][p]['RX_ANGLE_STBD'] = data['RRA'][pRRA[p]]['RX_ANGLE'][data['XYZ'][p]['RX_BEAM_IDX_STBD']] / 100

				data['XYZ'][p]['RX_ANGLE'] = [data['XYZ'][p]['RX_ANGLE_PORT'], data['XYZ'][p]['RX_ANGLE_STBD']]  # store both

				if print_updates:
					print('ping', p, 'has RX angles port/stbd IDX',
						  data['XYZ'][p]['RX_BEAM_IDX_PORT'], '/', data['XYZ'][p]['RX_BEAM_IDX_STBD'], ' and ANGLES ',
						  data['XYZ'][p]['RX_ANGLE_PORT'], '/',
						  data['XYZ'][p]['RX_ANGLE_STBD'])

			else:
				data['XYZ'][p]['RX_ANGLE'] = (np.asarray(data['RRA'][pRRA[p]]['RX_ANGLE'])/100).tolist()  # store all angles

		del data['RRA']  # outermost valid RX angles have been stored in XYZ, RRA is no longer needed
	# del data['RTP']

	print('data has fields ', data.keys())
	print('.ALL RTP fields for first stored datagram =', data['RTP'][0].keys())

	if print_updates:
		print("\nFinished parsing file:", filename)
		fields = [f for f in data.keys() if f != 'fname']
		for field in fields:
			print(field, len(data[field]))

	# print('data[POS] =', data['POS'])

	return data


def interpretMode(self, data, print_updates):
	# interpret runtime parameters for each ping and store in XYZ dict prior to sorting
	# nominal frequencies for most models; EM712 .all (SIS 4) assumed 40-100 kHz (40-70/70-100 options in SIS 5)
	# EM2040 frequencies for SIS 4 stored in ping mode; EM2040 frequencies for SIS 5 are stored in runtime parameter
	# text and are updated in sortDetectionsAccuracy if available; NA is used as a placeholder here

	# SIS 5 high-frequency models (2040/2042/2045) store operating frequency in runtime text;
	# interpretMode uses NA as a placeholder and sortDetectionsCoverage updates it later.
	freq_dict = {'122': '12 kHz', '124': '12 kHz',
				 '302': '30 kHz', '304': '30 kHz',
				 '710': '70-100 kHz', '712': '40-100 kHz',
				 '2040': 'NA',
				 '2042': 'NA',
				 '2045': 'NA',
				 '850': 'NA'}

	for f in range(len(data)):
		missing_mode = False
		ftype = data[f]['fname'].rsplit('.', 1)[1].lower()

		if ftype == 'all':  # interpret .all modes from binary string
			# KM ping modes for 1: EM3000, 2: EM3002, 3: EM2000,710,300,302,120,122, 4: EM2040
			# See KM runtime parameter datagram format for models listed
			# list of models that originally used this datagram format AND later models that produce .kmall
			# that may have been converted to .all using Kongsberg utilities during software transitions; note that
			# EM2040 is a special case, and use of this list may depend on mode being interpreted below
			all_model_list = [710, 712, 300, 302, 304, 120, 122, 124]

			mode_dict = {'3000': {'0000': 'Nearfield (4 deg)', '0001': 'Normal (1.5 deg)', '0010': 'Target Detect'},
						 '3002': {'0000': 'Wide TX (4 deg)', '0001': 'Normal TX (1.5 deg)'},
						 '9999': {'0000': 'Very Shallow', '0001': 'Shallow', '0010': 'Medium',
								  '0011': 'Deep', '0100': 'Very Deep', '0101': 'Extra Deep'},
						 '2040': {'0000': '200 kHz', '0001': '300 kHz', '0010': '400 kHz'}}

			# pulse and swath modes for EM2040, 710/12, 302, 122, and later models converted from .kmall to .all
			pulse_dict = {'00': 'CW', '01': 'Mixed', '10': 'FM'}
			pulse_dict_2040C = {'0': 'CW', '1': 'FM'}
			swath_dict = {'00': 'Single Swath', '01': 'Dual Swath (Fixed)', '10': 'Dual Swath (Dynamic)'}

			# loop through all pings
			for p in range(len(data[f]['XYZ'])):
				# print('binary mode as parsed = ', data[f]['XYZ'][p]['MODE'])
				bin_temp = "{0:b}".format(data[f]['XYZ'][p]['MODE']).zfill(8)  # binary str
				ping_temp = bin_temp[-4:]  # last 4 bytes specify ping mode based on model
				model_temp = str(data[f]['XYZ'][p]['MODEL']).strip()

				# check model to reference correct key in ping mode dict
				if np.isin(data[f]['XYZ'][p]['MODEL'], all_model_list + [2000, 1002]):
					model_temp = '9999'  # set model_temp to reference mode_list dict for all applicable models

				data[f]['XYZ'][p]['PING_MODE'] = mode_dict[model_temp][ping_temp]

				# interpret pulse form and swath mode based on model
				# print('working on modes for model: ', data[f]['XYZ'][p]['MODEL'])

				if np.isin(data[f]['XYZ'][p]['MODEL'], all_model_list + [2040]):  # reduced models for swath and pulse
					data[f]['XYZ'][p]['SWATH_MODE'] = swath_dict[bin_temp[-8:-6]]  # swath mode from binary str
					data[f]['XYZ'][p]['PULSE_FORM'] = pulse_dict[bin_temp[-6:-4]]  # pulse form from binary str

					if data[f]['XYZ'][p]['MODEL'] == 2040:  # EM2040 .all format stores freq mode in ping mode
						# print('assigning EM2040 frequency from ping mode for .all format')
						data[f]['XYZ'][p]['FREQUENCY'] = data[f]['XYZ'][p]['PING_MODE']

					else:
						# print('assigning non-EM2040 frequency from model for .all format')
						data[f]['XYZ'][p]['FREQUENCY'] = freq_dict.get(str(data[f]['XYZ'][p]['MODEL']), 'NA')

				elif data[f]['XYZ'][p]['MODEL'] == '2040C':  # special cases for EM2040C
					data[f]['XYZ'][p]['SWATH_MODE'] = pulse_dict_2040C[bin_temp[-7:-6]]  # swath mode from binary str
					data[f]['XYZ'][p]['FREQUENCY'] = 'NA'  # future: parse from binary (format: 180 kHz + bin*10kHz)

				else:  # specify NA if not in model list for this interpretation
					data[f]['XYZ'][p]['PULSE_FORM'] = 'NA'
					data[f]['XYZ'][p]['SWATH_MODE'] = 'NA'
					data[f]['XYZ'][p]['FREQUENCY'] = 'NA'
					missing_mode = True

				if print_updates:
					ping = data[f]['XYZ'][p]
					# Debug print removed

		elif ftype == 'kmall':  # interpret .kmall modes from parsed fields
			# depth mode list for AUTOMATIC selection; add 100 for MANUAL selection (e.g., '101': 'Shallow (Manual))
			mode_dict = {'0': 'Very Shallow', '1': 'Shallow', '2': 'Medium', '3': 'Deep',
						 '4': 'Deeper', '5': 'Very Deep', '6': 'Extra Deep', '7': 'Extreme Deep'}

			# pulse and swath modes for .kmall (assumed not model-dependent, applicable for all SIS 5 installs)
			pulse_dict = {'0': 'CW', '1': 'Mixed', '2': 'FM'}

			# depth, pulse in pingInfo from MRZ dg; swath mode, freq in IOP dg runtime text (sortDetectionsCoverage or sortDetectionsAccuracy)
			# swath_dict = {'0': 'Single Swath', '1': 'Dual Swath'}

			for p in range(len(data[f]['XYZ'])):
				# get depth mode from list and add qualifier if manually selected
				# print('for ping p=', p, 'depthMode is', data[f]['RTP'][p]['depthMode'])
				# older PKLs may lack these fields; keep any mode already stored with the ping, otherwise NA
				ping = data[f]['XYZ'][p]
				depth_mode = data[f]['RTP'][p].get('depthMode')
				if depth_mode is None:
					ping['PING_MODE'] = ping.get('PING_MODE') or 'NA'
				else:
					manual_mode = depth_mode >= 100  # check if manual selection
					mode_idx = str(depth_mode)[-1]  # get last character for depth mode
					ping['PING_MODE'] = mode_dict.get(mode_idx, 'NA') + (' (Manual)' if manual_mode else '')
				pulse_form = data[f]['RTP'][p].get('pulseForm')
				if pulse_form is None:
					ping['PULSE_FORM'] = ping.get('PULSE_FORM') or 'NA'
				else:
					ping['PULSE_FORM'] = pulse_dict.get(str(pulse_form), 'NA')

				# store default frequency based on model, update from runtime param text in sortCoverageDetections
				# data[f]['XYZ'][p]['FREQUENCY'] = freq_dict[str(data[f]['XYZ'][p]['MODEL'])]
				# print('looking at SIS 5 model: ', data[f]['HDR'][p]['echoSounderID'])
				echo_id = data[f]['HDR'][p].get('echoSounderID', '')
				data[f]['XYZ'][p]['FREQUENCY'] = freq_dict.get(str(echo_id), 'NA')

				if print_updates:
					ping = data[f]['XYZ'][p]
					# Debug print removed

		elif ftype == 'gsf':
			# Coverage-only GSF import: modes / runtime params are not available
			for p in range(len(data[f]['XYZ'])):
				for k in ('PING_MODE', 'PULSE_FORM', 'SWATH_MODE', 'FREQUENCY'):
					data[f]['XYZ'][p].setdefault(k, 'NA')

		else:
			print('UNSUPPORTED FTYPE --> NOT INTERPRETING MODES!')

		if missing_mode:
			self.update_log('Warning: missing mode info in ' + data[f]['fname'].rsplit('/', 1)[-1] +
					   '\nPoint color options may be limited due to missing mode info')

	if print_updates:
		print('\nDone interpreting modes...')

	return data


def _gsf_reader_candidate_dirs():
	"""Possible mbtoolkit reader locations (dev tree, PyInstaller bundle, beside exe)."""
	roots = []
	# Normal source layout: <project>/libs/swath_fun.py → project root
	roots.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
	# PyInstaller onefile/onedir extraction root
	meipass = getattr(sys, '_MEIPASS', None)
	if meipass:
		roots.append(meipass)
	# Optional sidecar next to the frozen executable
	if getattr(sys, 'frozen', False):
		roots.append(os.path.dirname(os.path.abspath(sys.executable)))

	candidates = []
	seen = set()
	for root in roots:
		if not root:
			continue
		root = os.path.abspath(root)
		if root in seen:
			continue
		seen.add(root)
		for folder in ('mbtoolkit_gsf', 'mbtoolkit'):
			candidates.append(os.path.join(root, folder, 'readers', 'base'))
	return candidates


def mbtoolkit_gsf_missing_message():
	return (
		'GSF support requires mbtoolkit '
		f'(download from {_MBTOOLKIT_URL}). '
		'Place it as mbtoolkit/ or mbtoolkit_gsf/ next to this project so '
		'readers/base/pygsf.py is available.'
	)


def gsf_support_available():
	"""Return True if mbtoolkit GSF reader (pygsf) can be loaded."""
	global _GSF_AVAILABLE
	if _GSF_AVAILABLE is not None:
		return _GSF_AVAILABLE
	try:
		_load_gsf_reader()
		_GSF_AVAILABLE = True
	except Exception:
		_GSF_AVAILABLE = False
	return _GSF_AVAILABLE


def _load_gsf_reader():
	"""Load GSFREADER and SWATH_BATHYMETRY from mbtoolkit pygsf."""
	global _GSF_READER_CLS, _GSF_SWATH_ID, _GSF_READER_BASE_DIR
	if _GSF_READER_CLS is not None:
		return _GSF_READER_CLS, _GSF_SWATH_ID

	errors = []
	for base_dir in _gsf_reader_candidate_dirs():
		init_path = os.path.join(base_dir, '__init__.py')
		pygsf_path = os.path.join(base_dir, 'pygsf.py')
		if not (os.path.isfile(init_path) and os.path.isfile(pygsf_path)):
			errors.append(f'missing reader at {base_dir}')
			continue
		try:
			spec = importlib.util.spec_from_file_location('mbtoolkit_gsf_readers_base', init_path)
			if spec is None or spec.loader is None:
				errors.append(f'could not create import spec for {init_path}')
				continue
			mod = importlib.util.module_from_spec(spec)
			spec.loader.exec_module(mod)
			if not hasattr(mod, 'GSFREADER') or not hasattr(mod, 'SWATH_BATHYMETRY'):
				errors.append(f'{init_path} does not export GSFREADER/SWATH_BATHYMETRY')
				continue
			_GSF_READER_CLS = mod.GSFREADER
			_GSF_SWATH_ID = mod.SWATH_BATHYMETRY
			_GSF_READER_BASE_DIR = base_dir
			return _GSF_READER_CLS, _GSF_SWATH_ID
		except Exception as exc:
			errors.append(f'{base_dir}: {exc}')

	raise ImportError(
		mbtoolkit_gsf_missing_message() +
		((' Details: ' + '; '.join(errors)) if errors else '')
	)


def readGSFswath(self, filename, print_updates=False, parse_params_only=False):
	"""Parse coverage-relevant fields from a GSF file (depth / across / BS / beam flags).

	Uses the bundled mbtoolkit pure-Python reader. Returns a data dict shaped like
	readALLswath so sortDetectionsCoverage can reuse ALL-style XYZ keys. Mode / install /
	runtime parameters are filled with NA / zeros (coverage-only import).
	"""
	if not gsf_support_available():
		raise ImportError(mbtoolkit_gsf_missing_message())

	GSFREADER, SWATH_BATHYMETRY = _load_gsf_reader()
	begin_file_parse()

	data = {
		'fname': filename,
		'XYZ': {},
		'RTP': {},
		'IP': {},
		'RRA': {},
		'POS': {},
	}

	reader = GSFREADER(filename)
	last_ping_start = 0
	ping_i = 0

	try:
		while reader.moreData():
			check_cancel()
			nbytes, recid, dg = reader.readDatagram()
			if recid != SWATH_BATHYMETRY or dg is None:
				continue

			reader.scalefactorsd = dg.read(reader.scalefactorsd, headeronly=False)
			nbeams = int(getattr(dg, 'numbeams', 0) or 0)
			if nbeams <= 0 or len(dg.DEPTH_ARRAY) == 0:
				continue

			depth = np.asarray(dg.DEPTH_ARRAY, dtype=float)
			across = (np.asarray(dg.ACROSS_TRACK_ARRAY, dtype=float)
			          if len(dg.ACROSS_TRACK_ARRAY) == nbeams
			          else np.zeros(nbeams, dtype=float))
			angle = (np.asarray(dg.BEAM_ANGLE_ARRAY, dtype=float)
			         if len(dg.BEAM_ANGLE_ARRAY) == nbeams
			         else np.zeros(nbeams, dtype=float))

			if len(dg.MEAN_REL_AMPLITUDE_ARRAY) == nbeams:
				bs = np.asarray(dg.MEAN_REL_AMPLITUDE_ARRAY, dtype=float)
			elif len(dg.MEAN_CAL_AMPLITUDE_ARRAY) == nbeams:
				bs = np.asarray(dg.MEAN_CAL_AMPLITUDE_ARRAY, dtype=float)
			else:
				bs = np.zeros(nbeams, dtype=float)

			if len(dg.BEAM_FLAGS_ARRAY) == nbeams:
				flags = np.asarray(dg.BEAM_FLAGS_ARRAY, dtype=np.uint8)
			else:
				flags = np.zeros(nbeams, dtype=np.uint8)

			# GSF ignore/reject bit (0x01); also reject non-finite depth/across
			valid = ((flags & 0x01) == 0) & np.isfinite(depth) & np.isfinite(across)
			# ALL-style detection info: valid < 128
			det_info = np.where(valid, 0, 128).astype(np.uint8)

			try:
				dt = datetime.datetime.utcfromtimestamp(float(dg.timestamp))
			except (OverflowError, OSError, ValueError, TypeError):
				dt = datetime.datetime(1, 1, 1, 0, 0)

			ping_start = int(getattr(dg, 'offset', 0) or 0)
			bytes_from_last = max(0, ping_start - last_ping_start) if ping_i > 0 else 0
			last_ping_start = ping_start

			# Params-only scan: keep a timestamped ping stub without sounding arrays
			if parse_params_only:
				xyz = {
					'RX_DEPTH': [0.0],
					'RX_ACROSS': [0.0],
					'RX_BS': [0.0],
					'RX_ANGLE': [0.0],
					'RX_DET_INFO': [128],
					'datetime': dt,
					'DATE': int(dt.strftime('%Y%m%d')) if dt.year > 1 else 0,
					'TIME': int((dt.hour * 3600 + dt.minute * 60 + dt.second) * 1000 +
					            dt.microsecond // 1000) if dt.year > 1 else 0,
				}
			else:
				xyz = {
					'RX_DEPTH': depth.tolist(),
					'RX_ACROSS': across.tolist(),
					'RX_BS': bs.tolist(),
					'RX_ANGLE': angle.tolist(),
					'RX_DET_INFO': det_info.tolist(),
					'datetime': dt,
					'DATE': int(dt.strftime('%Y%m%d')) if dt.year > 1 else 0,
					'TIME': int((dt.hour * 3600 + dt.minute * 60 + dt.second) * 1000 +
					            dt.microsecond // 1000) if dt.year > 1 else 0,
				}

			xyz.update({
				'MODEL': 'GSF',
				'SYS_SN': 'NA',
				'PING_MODE': 'NA',
				'PULSE_FORM': 'NA',
				'SWATH_MODE': 'NA',
				'FREQUENCY': 'NA',
				'MAX_PORT_DEG': 'NA',
				'MAX_STBD_DEG': 'NA',
				'MAX_PORT_M': 'NA',
				'MAX_STBD_M': 'NA',
				'TX_X_M': 0.0, 'TX_Y_M': 0.0, 'TX_Z_M': 0.0,
				'TX_R_DEG': 0.0, 'TX_P_DEG': 0.0, 'TX_H_DEG': 0.0,
				'RX_X_M': 0.0, 'RX_Y_M': 0.0, 'RX_Z_M': 0.0,
				'RX_R_DEG': 0.0, 'RX_P_DEG': 0.0, 'RX_H_DEG': 0.0,
				'WL_Z_M': 0.0,
				'APS_NUM': -1, 'APS_X_M': 0.0, 'APS_Y_M': 0.0, 'APS_Z_M': 0.0,
				'BYTES_FROM_LAST_PING': bytes_from_last,
			})

			data['XYZ'][ping_i] = xyz
			ping_i += 1

			if print_updates and ping_i % 500 == 0:
				print(f'GSF parse: {ping_i} pings from {os.path.basename(filename)}')

	finally:
		reader.close()

	if print_updates:
		print(f'GSF parse complete: {ping_i} pings from {os.path.basename(filename)}')

	return data


def readKMALLswath(self, filename, print_updates=False, include_skm=False, parse_params_only=False,
                   read_mode='full', save_index_file=True, index_dir=None):
	# parse .kmall swath data and relevant parameters for:
	# 1. coverage (outermost soundings only)
	# 2. accuracy assessment (full swath)
	# 3. runtime and installation parameters only (parameter tracking, no swath data)
	# note that position is returned for all cases
	# note that acquisition parameters and raw range and angle data are copied to the ping data/time, and are not stored
	# separately for these purposes (this is slower/larger, but simpler for sorting in coverage or accuracy testing)
	# likewise, if params only are parsed, the most recent RTP or IP data are copied to the next valid ping time (and
	# ensuing XYZ datagrams are skipped until another param datagram is found; no swath data are parsed or stored)

	km = kmall_data(filename, save_index_file=save_index_file, index_dir=index_dir)  # kmall_data class inheriting kmall class and adding extract_dg method
	begin_file_parse()
	km.load_or_index_file()
	km.report_packet_types()

	# Single-pass extraction of IOP, IIP, MRZ, and optionally SKM
	km.extract_coverage_datagrams(read_mode=read_mode,
	                               include_skm=include_skm,
	                               parse_params_only=parse_params_only)

	if parse_params_only:  # save runtime and installation parameters
		data_xyz = {'XYZ': km.mrz['pingInfo']}
		include_skm = False

	else:  # get sounding data for coverage / plotting / archive conversion

		if print_updates:
			print('parsed KM file, first ping in km.mrz[pingInfo] =', km.mrz['pingInfo'][0])
			print('in readKMALLswath, kmall file has km.mrz[sounding][0].keys = ', km.mrz['sounding'][0].keys())

		# Swath Coverage uses Kongsberg reference-frame coordinates (y/z_reRefPoint_m),
		# not UTM eastings/northings — skip lat/lon/UTM for plot mode.
		if read_mode != 'plot':
			for p in range(len(km.mrz['pingInfo'])):

				num_soundings = len(km.mrz['sounding'][p]['z_reRefPoint_m'])

				km.mrz['sounding'][p]['lat'] = (np.asarray(km.mrz['sounding'][p]['deltaLatitude_deg']) +
												km.mrz['pingInfo'][p]['latitude_deg']).tolist()
				km.mrz['sounding'][p]['lon'] = (np.asarray(km.mrz['sounding'][p]['deltaLongitude_deg']) +
												km.mrz['pingInfo'][p]['longitude_deg']).tolist()

				temp_lat = km.mrz['sounding'][p]['lat']
				temp_lon = km.mrz['sounding'][p]['lon']

				e, n, zone = [], [], []
				for s in range(num_soundings):
					e_temp, n_temp, zone_temp, letter_temp = utm.from_latlon(temp_lat[s], temp_lon[s])
					e.append(e_temp)
					n.append(n_temp)
					zone.append(str(zone_temp) + letter_temp)

				km.mrz['sounding'][p]['e'] = e
				km.mrz['sounding'][p]['n'] = n
				km.mrz['sounding'][p]['utm_zone'] = zone

		data_xyz = {'XYZ': km.mrz['sounding']}

	data = {'fname': filename.rsplit('/')[-1],
			'HDR': km.mrz['header'],
			'RTP': km.mrz['pingInfo'],
			'cmnPart': km.mrz['cmnPart'],  # Add cmnPart to access swathsPerPing
			'IOP': km.iop,
			'IP': km.iip,
			'SPO': getattr(km, 'spo', None) or {},
			'start_byte': km.mrz['start_byte']}

	data.update(data_xyz)  # add the XYZ data from either course (full swath data or pinginfo only)

	if include_skm and hasattr(km, 'skm'):
		data['SKM'] = km.skm

	km.closeFile()

	return data


def readASCIIswath(self, filename, utm_zone=''):
# get sounding data and store in a way that makes sorting simple or unnecessary in sortDetectionsAccuracy
	det_key_list = ['fname', 'model', 'datetime', 'date', 'time', 'sn',
					'lat', 'lon', 'x', 'y', 'z', 'z_re_wl', 'n', 'e', 'utm_zone', 'bs', 'rx_angle',
					'ping_mode', 'pulse_form', 'swath_mode', 'frequency',
					'max_port_deg', 'max_stbd_deg', 'max_port_m', 'max_stbd_m',
					'tx_x_m', 'tx_y_m', 'tx_z_m', 'aps_x_m', 'aps_y_m', 'aps_z_m', 'wl_z_m',
					'ping_e', 'ping_n', 'ping_utm_zone']

	data = {k: [] for k in det_key_list}

	ascii_key_list = {'Date Time': 'datetime',
					  'Vessel X': 'ping_e',
					  'Vessel Y': 'ping_n',
					  'Ping': 'ping_num',
					  'Beam': 'beam_num',
					  'Footprint X': 'e',
					  'Footprint Y': 'n',
					  'Footprint Z': 'z'}

	ascii_key_list = ['datetime', 'ping_e', 'ping_n', 'x', 'y', 'z']

	data['fname'] = filename.rsplit('/')[-1]

	print('parsing ASCII soundings data')
	fid_ascii = open(filename, 'r')

	for line in fid_ascii:
		# print('looking at ASCII sounding line = ', line)
		if line[0] != '#':  # skip header
			# print('not a header, parsing line: ', line)
			# temp = line.replace('\n', '').split(",")
			temp = line.replace(',', ' ').strip().rstrip().split()
			data['date'].append(temp[0])  # ping date
			data['time'].append(temp[1])  # ping time
			data['ping_e'].append(temp[2])  # vessel easting
			data['ping_n'].append(temp[3])  # vessel northing
			# data['ping_num'].append(temp[4])  # ping number
			# data['beam_num'].append(temp[5])  # beam number
			data['e'].append(temp[6])  # sounding e
			data['n'].append(temp[7])  # sounding n
			data['z'].append(temp[8])  # sounding z
			data['utm_zone'].append(utm_zone)  # sounding UTM zone is assumed to be same as ref surf input

			# print('len of data is now ', len(data['date']))

		else:
			print('found header.. skipping...')


	print('survived parsing ASCII soundings! --> total sounding count =', len(data['date']))

	# convert ping location to lat lon
	for s in range(len(data['ping_e'])):
		lat, lon = utm.to_latlon(data['e'][s],
								 data['n'][s],
								 northern=utm_zone.find('N'))
		data['ping_lat'].append(lat)
		data['ping_lon'].append(lon)

	#### LEAVE OFF HERE: convert date and time to datetime


	# subtract ship position from sounding locations to get deltaX, deltaY, deltaZ for each
	# get acrosstrack distance from deltaX, deltaY
	# get beam angle from
	# get unique number of pings
	# for p in number of pings
		# get number of soundings
		# convert

	data = {'fname': filename.rsplit('/')[-1],
			'XYZ': [],
			'HDR': [],
			'RTP': [],
			'IOP': [],
			'IP': [],
			'SKM': [],
			'start_byte': 0}

	return data



def adjust_depth_ref(det, depth_ref='raw data'):
	# calculate an alongtrack (dx), acrosstrack (dy), and vertical (dz) adjustment for each entry in detection dict to
	# shift the parsed soundings to the desired reference point ('raw', 'origin', 'tx array', or 'waterline')
	# Note: this considers only installation offsets; it does not account for attitude-induced diffs in ref locations;
	# all adjustments are in the Kongsberg reference frame convention, with +X FWD, +Y STBD, and +Z DOWN; the output
	# is the set of adjustments to add to X, Y, and Z in the Kongsberg frame to shift the reference point, assuming
	# level trim

	# Check if detection dictionary is empty or has no soundings
	if not det or 'fname' not in det or len(det['fname']) == 0:
		print('WARNING: Empty detection dictionary in adjust_depth_ref, returning empty lists')
		return [], [], []

	if not all([k in det.keys() for k in ['tx_x_m', 'tx_y_m', 'aps_x_m', 'aps_y_m', 'wl_z_m']]):
		print('WARNING: in adjust_depth_ref, resetting depth ref from ', depth_ref,
			  'to "raw data" for this detection dict because not all offsets are available for further transformation')
		depth_ref = 'raw data'

	if depth_ref == 'raw data':
		# use depth reference native to the sonar file if desired, or if fields for further adjustment are not available
		# return dz = 0 for all pings
		print('returning all zeros')
		dx = [0] * len(det['fname'])
		dy = deepcopy(dx)
		dz = deepcopy(dx)

	elif depth_ref == 'tx array':  # adjust to TX array
		print('adjusting to tx array')
		# .ALL depths from TX array: add 0 to Z, adjust X and Y from active pos system to origin then to TX array
		# .KMALL depths from origin: subtract offsets of TX array (positive down, stbd); e.g., if TX array is below and
		# to stbd of origin, subtracting the (positive) array offsets decreases the distances w.r.t. TX, as expected
		offsets = [(-1*det['tx_x_m'][p],
					-1*det['tx_y_m'][p],
					-1*det['tx_z_m'][p]) if det['fname'][p].rsplit('.')[-1] == 'kmall' else
				   (det['aps_x_m'][p] - det['tx_x_m'][p],
					det['aps_y_m'][p] - det['tx_y_m'][p],
					0) for p in range(len(det['fname']))]

		if offsets:
			dx, dy, dz = [list(tup) for tup in zip(*offsets)]
		else:
			dx, dy, dz = [], [], []

	else:  # adjust to origin, then waterline if necessary
		print('adjusting to origin')
		# .ALL depths from TX array: add offsets of TX array (positive down, stbd); e.g., if TX array is below and to
		# stbd of origin, adding the (positive) array offsets increases the distances w.r.t. origin, as expected
		# .KMALL depths from origin: add 0 (no change required)
		# dz has len = number of pings, not number of detections
		# print('calculating dz from file-specific depth ref to origin')
		offsets = [(det['aps_x_m'][p],
					det['aps_y_m'][p],
					det['tx_z_m'][p]) if det['fname'][p].rsplit('.')[-1] == 'all' else
				   (0, 0, 0) for p in range(len(det['fname']))]

		if offsets:
			dx, dy, dz = [list(tup) for tup in zip(*offsets)]
		else:
			dx, dy, dz = [], [], []

		if depth_ref == 'waterline':
			print('now adjusting from origin to waterline')
			# print('calculating dz from origin to waterline, then adding')
			# waterline is positive down; after adjusting depths to origin, subtract waterline offset; e.g., if the
			# waterline is above the origin, subtracting the (negative) WL increases the depths, as expected
			# .ALL depths from TX array: add Z offset of TX array and subtract waterline offset (both positive down)
			# .KMALL depths from origin: subtract waterline offset (positive down)
			if dz:
				dz = [dz1 - dz2 for dz1, dz2 in zip(dz, det['wl_z_m'])]
			else:
				dz = []

	return dx, dy, dz


def verifyModelAndModes(det, verify_modes=True):
	# verify system model, serial number, and (optionally) ping mode, pulse form, and swath mode in a set of files
	# sort by time
	# print('sorting detections by time')
	sort_idx = np.argsort(det['datetime'])
	# print('got sort_idx = ', sort_idx)

	# model_sorted = det['model'][sort_idx]
	# sn_sorted = det['sn'])[sort_idx]
	# ping_mode_sorted = np.asarray(det['ping_mode'])[sort_idx]
	# swath_mode_sorted = det['swath_mode'][sort_idx]
	# pulse_form_sorted = det['pulse_form'][sort_idx]

	sys_info_keys = ['model', 'sn', 'ping_mode', 'swath_mode', 'pulse_form']
	sys_info = {k: [np.asarray(det[k])[sort_idx[0]]] for k in sys_info_keys + ['datetime', 'fname']}  # initial values

	# for k in sys_info_keys:  # initialize system info dict with earliest values
	# 	sys_info[k] = [np.asarray(det[k])[sort_idx[0]]]

	# print('starting to verify model and modes through all detections, starting with initial sys_info:', sys_info)

	for s in sort_idx:
		for k in sys_info_keys:
			if det[k][s] != sys_info[k][-1]:
				print('***found new parameter: ', k, ' changed from ', sys_info[k][-1], ' to ', det[k][s])
				for j in sys_info_keys + ['datetime', 'fname']:
					print('appending ', det[j][s], 'at time', det['datetime'][s].strftime('%Y-%m-%d %H:%M:%S.%f'))
					sys_info[j].append(det[j][s])

	# print('finished sorting/checking model and mode info: sys_info is now: ', sys_info)

	return sys_info


class kmall_data(kmall):
	# test class inheriting kmall class with method to extract any datagram (based on extract attitude method)
	def __init__(self, filename, dg_name=None, save_index_file=True, index_dir=None):
		super(kmall_data, self).__init__(filename)  # pass the filename to kmall module (only argument required)
		self.save_index_file = save_index_file
		self.index_dir = _normalized_index_dir(index_dir)

	def _index_cache_path(self):
		return kmall_index_cache_path(self.filename, index_dir=self.index_dir)

	def _index_cache_candidates(self):
		return kmall_index_cache_candidates(self.filename, index_dir=self.index_dir)

	def _source_key(self):
		return os.path.normcase(os.path.abspath(self.filename))

	def _apply_index_cache(self, cache):
		self.file_size = cache['file_size']
		self.msgoffset = cache['msgoffset']
		self.msgsize = cache['msgsize']
		self.msgtime = cache['msgtime']
		self.msgtype = cache['msgtype']
		self.pktcnt = cache['pktcnt']
		# Index is optional; coverage parsing only needs msgoffset/msgtype lists.
		self.Index = cache.get('Index')

	def _try_load_index_cache(self, cache_path, mtime, size):
		try:
			with open(cache_path, 'rb') as cache_fid:
				cache = pickle.load(cache_fid)
			if cache.get('mtime') != mtime or cache.get('size') != size:
				return False
			source = cache.get('source')
			if source and source != self._source_key():
				return False
			self._apply_index_cache(cache)
			return True
		except (OSError, EOFError, pickle.UnpicklingError, KeyError, ValueError, ModuleNotFoundError):
			try:
				os.remove(cache_path)
			except OSError:
				pass
			return False

	def _save_index_cache(self, mtime, size):
		try:
			cache_path = self._index_cache_path()
			cache_dir = os.path.dirname(cache_path)
			if cache_dir:
				os.makedirs(cache_dir, exist_ok=True)
			cache = {'mtime': mtime,
			         'size': size,
			         'source': self._source_key(),
			         'file_size': self.file_size,
			         'msgoffset': self.msgoffset,
			         'msgsize': self.msgsize,
			         'msgtime': self.msgtime,
			         'msgtype': self.msgtype,
			         'pktcnt': self.pktcnt}
			with open(cache_path, 'wb') as cache_fid:
				pickle.dump(cache, cache_fid, protocol=pickle.HIGHEST_PROTOCOL)
			# Keep the raw directory clean when using a custom index directory.
			sidecar = kmall_index_sidecar_path(self.filename)
			if os.path.normcase(os.path.abspath(cache_path)) != os.path.normcase(os.path.abspath(sidecar)):
				try:
					if os.path.exists(sidecar):
						os.remove(sidecar)
				except OSError:
					pass
		except OSError:
			pass

	def load_or_index_file(self):
		"""Load cached datagram index or build a new one keyed by path, mtime, and size."""
		try:
			st = os.stat(self.filename)
		except OSError:
			self.index_file()
			return

		preferred = self._index_cache_path()
		for cache_path in self._index_cache_candidates():
			if os.path.exists(cache_path) and self._try_load_index_cache(cache_path, st.st_mtime, st.st_size):
				if self.save_index_file and os.path.normcase(os.path.abspath(cache_path)) != os.path.normcase(os.path.abspath(preferred)):
					self._save_index_cache(st.st_mtime, st.st_size)
				return

		self.index_file()
		if self.save_index_file:
			self._save_index_cache(st.st_mtime, st.st_size)

	@staticmethod
	def _sounding_fields_to_dict(fields):
		return {'soundingIndex': fields[0],
		        'txSectorNumb': fields[1],
		        'detectionType': fields[2],
		        'detectionMethod': fields[3],
		        'rejectionInfo1': fields[4],
		        'rejectionInfo2': fields[5],
		        'postProcessingInfo': fields[6],
		        'detectionClass': fields[7],
		        'detectionConfidenceLevel': fields[8],
		        'padding': fields[9],
		        'rangeFactor': fields[10],
		        'qualityFactor': fields[11],
		        'detectionUncertaintyVer_m': fields[12],
		        'detectionUncertaintyHor_m': fields[13],
		        'detectionWindowLength_sec': fields[14],
		        'echoLength_sec': fields[15],
		        'WCBeamNumb': fields[16],
		        'WCrange_samples': fields[17],
		        'WCNomBeamAngleAcross_deg': fields[18],
		        'meanAbsCoeff_dbPerkm': fields[19],
		        'reflectivity1_dB': fields[20],
		        'reflectivity2_dB': fields[21],
		        'receiverSensitivityApplied_dB': fields[22],
		        'sourceLevelApplied_dB': fields[23],
		        'BScalibration_dB': fields[24],
		        'TVG_dB': fields[25],
		        'beamAngleReRx_deg': fields[26],
		        'beamAngleCorrection_deg': fields[27],
		        'twoWayTravelTime_sec': fields[28],
		        'twoWayTravelTimeCorrection_sec': fields[29],
		        'deltaLatitude_deg': fields[30],
		        'deltaLongitude_deg': fields[31],
		        'z_reRefPoint_m': fields[32],
		        'y_reRefPoint_m': fields[33],
		        'x_reRefPoint_m': fields[34],
		        'beamIncAngleAdj_deg': fields[35],
		        'realTimeCleanInfo': fields[36]}

	def _unpack_soundings_bulk(self, chunk, indices):
		soundings = []
		for idx in indices:
			start = idx * _KMALL_SOUNDING_SIZE
			fields = _KMALL_SOUNDING_STRUCT.unpack_from(chunk, start)
			soundings.append(self._sounding_fields_to_dict(fields))
		return self.listofdicts2dictoflists(soundings)

	@staticmethod
	def _empty_sounding_dict():
		return {'detectionType': [],
		        'detectionMethod': [],
		        'z_reRefPoint_m': [],
		        'y_reRefPoint_m': [],
		        'reflectivity1_dB': [],
		        'reflectivity2_dB': [],
		        'beamAngleReRx_deg': []}

	def _read_mrz_plot_at_offset(self, offset):
		"""Plot-mode MRZ parse: outermost valid soundings only, no seabed imagery."""
		self.FID.seek(offset, 0)
		start = self.FID.tell()

		parsed = {}
		parsed['header'] = self.read_EMdgmHeader()
		num_bytes_dgm = parsed['header']['numBytesDgm']
		if num_bytes_dgm < _KMALL_MIN_DGRAM_SIZE or offset + num_bytes_dgm > self.file_size:
			raise ParseGuardError(
				f'Invalid MRZ datagram size {num_bytes_dgm} at offset {offset}'
			)
		parsed['partition'] = self.read_EMdgmMpartition()
		parsed['cmnPart'] = self.read_EMdgmMbody()
		parsed['pingInfo'] = self.read_EMdgmMRZ_pingInfo()

		num_tx_sectors = parsed['pingInfo']['numTxSectors']
		if num_tx_sectors < 0 or num_tx_sectors > MAX_KMALL_TX_SECTORS:
			raise ParseGuardError(f'Invalid numTxSectors: {num_tx_sectors}')
		for sector in range(num_tx_sectors):
			self.read_EMdgmMRZ_txSectorInfo()

		parsed['rxInfo'] = self.read_EMdgmMRZ_rxInfo()

		num_extra_classes = parsed['rxInfo']['numExtraDetectionClasses']
		num_soundings = (parsed['rxInfo']['numExtraDetections'] +
		                 parsed['rxInfo']['numSoundingsMaxMain'])
		validate_kmall_mrz_counts(
			num_tx_sectors, num_extra_classes, num_soundings, num_bytes_dgm, self.FID.tell() - start
		)

		for detclass in range(num_extra_classes):
			self.read_EMdgmMRZ_extraDetClassInfo()

		remaining = num_bytes_dgm - (self.FID.tell() - start)
		sounding_bytes = num_soundings * _KMALL_SOUNDING_SIZE
		if sounding_bytes > remaining:
			raise ParseGuardError(
				f'MRZ sounding block ({sounding_bytes} bytes) exceeds remaining datagram size'
			)

		if num_soundings > 0:
			chunk = self.FID.read(num_soundings * _KMALL_SOUNDING_SIZE)
			sounding_u8 = np.frombuffer(chunk, dtype=np.uint8).reshape(num_soundings, _KMALL_SOUNDING_SIZE)
			det_types = sounding_u8[:, _KMALL_SOUNDING_DET_TYPE_OFFSET]
			det_methods = sounding_u8[:, _KMALL_SOUNDING_DET_METHOD_OFFSET]
			valid = kmall_sounding_valid_mask(det_types, det_methods)
			y_dtype = np.dtype({
				'names': ['y'],
				'formats': ['<f4'],
				'offsets': [_KMALL_SOUNDING_Y_OFFSET],
				'itemsize': _KMALL_SOUNDING_SIZE,
			})
			y_all = np.frombuffer(chunk, dtype=y_dtype, count=num_soundings)['y']
			idx_port, idx_stbd = outermost_valid_by_across(valid, y_all)
			if idx_port is None:
				parsed['sounding'] = self._empty_sounding_dict()
			else:
				parsed['sounding'] = self._unpack_soundings_bulk(chunk, (idx_port, idx_stbd))
		else:
			parsed['sounding'] = self._empty_sounding_dict()

		parsed['start_byte'] = offset
		self.FID.seek(start + parsed['header']['numBytesDgm'], 0)
		return parsed

	def _read_mrz_param_at_offset(self, offset):
		"""Parameter-mode MRZ parse: ping metadata only."""
		self.FID.seek(offset, 0)
		start = self.FID.tell()

		parsed = {}
		parsed['header'] = self.read_EMdgmHeader()
		num_bytes_dgm = parsed['header']['numBytesDgm']
		if num_bytes_dgm < _KMALL_MIN_DGRAM_SIZE or offset + num_bytes_dgm > self.file_size:
			raise ParseGuardError(
				f'Invalid MRZ datagram size {num_bytes_dgm} at offset {offset}'
			)
		parsed['partition'] = self.read_EMdgmMpartition()
		parsed['cmnPart'] = self.read_EMdgmMbody()
		parsed['pingInfo'] = self.read_EMdgmMRZ_pingInfo()
		if parsed['pingInfo']['numTxSectors'] < 0 or parsed['pingInfo']['numTxSectors'] > MAX_KMALL_TX_SECTORS:
			raise ParseGuardError(
				f"Invalid numTxSectors: {parsed['pingInfo']['numTxSectors']}"
			)
		parsed['start_byte'] = offset

		self.FID.seek(start + num_bytes_dgm, 0)
		return parsed

	def extract_coverage_datagrams(self, read_mode='plot', include_skm=False, parse_params_only=False):
		"""Single-pass extraction of IOP, IIP, MRZ, SPO, and optionally SKM datagrams."""
		if self.Index is None:
			self.load_or_index_file()

		if self.FID is None:
			self.OpenFiletoRead()

		iop_list = []
		iip_list = []
		mrz_list = []
		spo_list = []
		skm_list = []

		dg_handlers = {"b'#IOP'": ('iop', self.read_EMdgmIOP, iop_list),
		               "b'#IIP'": ('iip', self.read_EMdgmIIP, iip_list),
		               "b'#SPO'": ('spo', self.read_EMdgmSPO, spo_list)}

		for offset, msgtype in zip(self.msgoffset, self.msgtype):
			check_cancel()
			if msgtype == "b'#MRZ'":
				if parse_params_only or read_mode == 'param':
					mrz_list.append(self._read_mrz_param_at_offset(offset))
				elif read_mode == 'plot':
					mrz_list.append(self._read_mrz_plot_at_offset(offset))
				else:
					self.FID.seek(offset, 0)
					parsed = self.read_EMdgmMRZ()
					parsed['start_byte'] = offset
					mrz_list.append(parsed)
			elif msgtype == "b'#SKM'" and include_skm:
				self.FID.seek(offset, 0)
				parsed = self.read_EMdgmSKM()
				parsed['start_byte'] = offset
				skm_list.append(parsed)
			elif msgtype in dg_handlers:
				_, reader, store_list = dg_handlers[msgtype]
				self.FID.seek(offset, 0)
				parsed = reader()
				parsed['start_byte'] = offset
				store_list.append(parsed)

		self.iop = self.listofdicts2dictoflists(iop_list)
		self.iip = self.listofdicts2dictoflists(iip_list)
		self.mrz = self.listofdicts2dictoflists(mrz_list)
		self.spo = self.listofdicts2dictoflists(spo_list)
		if include_skm:
			self.skm = self.listofdicts2dictoflists(skm_list)

		self.FID.seek(0, 0)

	def extract_dg(self, dg_name):  # extract dicts of datagram types, store in kmall_data class
		print('\n\nin extract_dg with dg_name = ', dg_name)
		# dict of allowable dg_names and associated dg IDs; based on extract_attitude method in kmall module
		dg_types = {'IOP': self.read_EMdgmIOP,
					'IIP': self.read_EMdgmIIP,
					'MRZ': self.read_EMdgmMRZ,
					'SKM': self.read_EMdgmSKM}

		if self.Index is None:
			print('*** indexing file! ***')
			self.load_or_index_file()

		if self.FID is None:
			self.OpenFiletoRead()

		# for each datagram type, get offsets, read datagrams, and store in key (e.g., MRZ stored in kjall.mrz)
		if dg_name == 'MRZinfo':  # extract ping info ONLY, and keep same format for output (kmall.mrz)
			dg_offsets = [x for x, y in zip(self.msgoffset, self.msgtype) if y == "b'#MRZ'"]
			mrzinfo = list()
			for offset in dg_offsets:  # read just header and ping info (adapted from read_EMdgmMRZ in kmall module)
				self.FID.seek(offset, 0)
				start = self.FID.tell()
				dg = {}
				dg['header'] = self.read_EMdgmHeader()
				self.FID.seek(16, 1)  # skip readEMdgmMpartition (2H = 4) and readEMdgmMbody (2H8B = 12)
				dg['pingInfo'] = self.read_EMdgmMRZ_pingInfo()

				# Seek to end of the packet
				self.FID.seek(start + dg['header']['numBytesDgm'], 0)
				dg['start_byte'] = offset

				# print('parsed = ', parsed)
				mrzinfo.append(dg)

			# convert list of dicts to dict of lists
			mrzinfo_final = self.listofdicts2dictoflists(mrzinfo)
			setattr(self, 'mrz', mrzinfo_final)  # kmall.mrz will include ping info only, not full soundings

		elif dg_name in list(dg_types):  # extract whole datagrams
			print('dg_name =', dg_name, ' is in dg_types')
			print('searching for ', "b'#" + dg_name + "'")
			dg_offsets = [x for x, y in zip(self.msgoffset, self.msgtype) if y == "b'#" + dg_name + "'"]  # + "]
			# print('got dg_offsets = ', dg_offsets)

			dg = list()
			for offset in dg_offsets:  # store all datagrams of this type
				self.FID.seek(offset, 0)
				parsed = dg_types[dg_name]()
				parsed['start_byte'] = offset
				# print('parsed = ', parsed)
				dg.append(parsed)

			# convert list of dicts to dict of lists
			print('setting attribute with dg_name.lower()=', dg_name.lower())
			dg_final = self.listofdicts2dictoflists(dg)
			setattr(self, dg_name.lower(), dg_final)

		self.FID.seek(0, 0)

		print('leaving extract_dg')
		return

	def extract_dg_optimized(self, dg_name, mode='full'):  # extract dicts of datagram types with mode selection
		"""
		Enhanced extract_dg with mode selection:
		- 'full': Complete datagram reading (current behavior)
		- 'plot': Plot-optimized reading (minimal data)
		- 'param': Parameter scanning only
		"""
		print('\n\nin extract_dg_optimized with dg_name = ', dg_name, ' and mode = ', mode)
		
		if self.Index is None:
			print('*** indexing file! ***')
			self.load_or_index_file()

		if self.FID is None:
			self.OpenFiletoRead()

		# Mode-specific extraction logic
		if dg_name == 'MRZ' and mode == 'plot':
			return self.extract_dg_plot_mode()
		elif dg_name == 'MRZ' and mode == 'param':
			return self.extract_dg_param_mode()
		else:
			# Use existing extract_dg for other cases
			return self.extract_dg(dg_name)

	def extract_dg_plot_mode(self):
		"""
		Plot-optimized MRZ extraction - reads only essential data for plotting
		"""
		print('Extracting MRZ in plot mode - essential data only')
		dg_offsets = [x for x, y in zip(self.msgoffset, self.msgtype) if y == "b'#MRZ'"]

		dg = [self._read_mrz_plot_at_offset(offset) for offset in dg_offsets]

		dg_final = self.listofdicts2dictoflists(dg)
		setattr(self, 'mrz', dg_final)
		self.FID.seek(0, 0)
		return

	def extract_dg_param_mode(self):
		"""
		Parameter scanning mode - extracts only parameter-related data
		"""
		print('Extracting MRZ in parameter mode - parameter data only')
		dg_offsets = [x for x, y in zip(self.msgoffset, self.msgtype) if y == "b'#MRZ'"]

		dg = [self._read_mrz_param_at_offset(offset) for offset in dg_offsets]

		dg_final = self.listofdicts2dictoflists(dg)
		setattr(self, 'mrz', dg_final)
		self.FID.seek(0, 0)
		return

	def read_EMdgmMRZ_sounding_essential(self):
		"""
		Read only essential sounding data for plotting.
		:return: A dictionary with essential sounding data
		"""
		fields = _KMALL_SOUNDING_STRUCT.unpack(self.FID.read(_KMALL_SOUNDING_SIZE))
		return self._sounding_fields_to_dict(fields)