/*
 * ORU^R01 -> FHIR R4 transaction Bundle transformer for Mirth Connect.
 *
 * This file is the readable source of truth. scripts/build_channel.py
 * injects it verbatim into mirth/channels/channel-template.xml to produce
 * mirth/channels/hl7-oru-to-fhir-r4.xml, so the channel and this file can
 * never drift apart. Edit HERE, then re-run the build script.
 *
 * Runtime notes (Mirth Connect 4.5.x):
 *  - Mirth runs JavaScript on Mozilla Rhino (rhino.languageversion=es6 by
 *    default on fresh installs), but ES6 support is partial. This script is
 *    deliberately ES5-style: var, string concatenation, no arrow functions,
 *    no template literals, no let/const, no destructuring.
 *  - msg is the inbound HL7v2 message as E4X XML, e.g.
 *    msg['PID']['PID.5']['PID.5.1'].toString() is the family name.
 *  - On success the script replaces msg with the JSON Bundle string,
 *    which the HTTP Sender destination POSTs to HAPI FHIR.
 *  - On validation failure it sets channelMap 'errorMessage' (used by the
 *    HL7v2 data-type Response Generation settings) and throws, so Mirth
 *    auto-generates an AE NACK and stores the message as ERROR (the
 *    engine-side dead letter). Destinations do not run for invalid input.
 *
 * Idempotency: resource IDs are deterministic functions of
 * MRN / filler order number / OBX code, and the Bundle uses PUT entries.
 * A device retry (same MSH-10, same content) therefore updates the same
 * FHIR resources instead of creating duplicates.
 */

// ---------------------------------------------------------------- helpers
function trim(s) {
    if (s === null || s === undefined) { return ''; }
    return String(s).replace(/^\s+|\s+$/g, '');
}

function field(segment, fieldName, componentName) {
    // Safe E4X field access: returns '' when anything along the path is absent.
    try {
        var node = segment[fieldName];
        if (node === null || node === undefined || node.length() === 0) { return ''; }
        if (componentName) {
            var comp = node[0][componentName];
            if (comp === null || comp === undefined || comp.length() === 0) { return ''; }
            return trim(comp[0].toString());
        }
        return trim(node[0].toString());
    } catch (e) {
        return '';
    }
}

function titleCase(s) {
    s = trim(s).toLowerCase();
    if (!s) { return s; }
    return s.replace(/(^|[\s\-'])([a-z])/g, function (m, sep, ch) {
        return sep + ch.toUpperCase();
    });
}

// Small deterministic string hash (djb2 variant, 32-bit) -> 8 hex chars.
// Not cryptographic; only used to build stable FHIR resource IDs.
// (h * 33 stays exact in a JS double; a 32-bit FNV multiply would not.)
function hash8(s) {
    var h = 5381;
    for (var i = 0; i < s.length; i++) {
        h = ((h * 33) ^ s.charCodeAt(i)) >>> 0;
    }
    var hex = h.toString(16);
    while (hex.length < 8) { hex = '0' + hex; }
    return hex;
}

function sanitizeId(s) {
    // FHIR id regex: [A-Za-z0-9\-\.]{1,64}
    return String(s).replace(/[^A-Za-z0-9\-\.]/g, '-').substring(0, 64);
}

// HL7 DTM (YYYYMMDDHHMMSS[.ffff][+/-ZZZZ]) -> FHIR dateTime.
// Missing offset defaults to +03:00 (Asia/Riyadh, the device timezone).
function hl7DtmToFhir(dtm) {
    dtm = trim(dtm);
    if (!dtm) { return null; }
    var m = dtm.match(/^(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?(?:\.\d+)?([+-]\d{4})?$/);
    if (!m) { return null; }
    if (!m[2] || !m[3]) { return m[1] + (m[2] ? '-' + m[2] : ''); } // date only
    var date = m[1] + '-' + m[2] + '-' + m[3];
    if (!m[4]) { return date; }
    var time = m[4] + ':' + (m[5] || '00') + ':' + (m[6] || '00');
    var offset = '+03:00';
    if (m[7]) { offset = m[7].substring(0, 3) + ':' + m[7].substring(3, 5); }
    return date + 'T' + time + offset;
}

function hl7DateToFhir(d) {
    d = trim(d);
    var m = d.match(/^(\d{4})(\d{2})?(\d{2})?/);
    if (!m) { return null; }
    if (m[2] && m[3]) { return m[1] + '-' + m[2] + '-' + m[3]; }
    if (m[2]) { return m[1] + '-' + m[2]; }
    return m[1];
}

function normalizeSex(code) {
    code = trim(code).toUpperCase();
    if (code === 'M' || code === 'MALE') { return 'male'; }
    if (code === 'F' || code === 'FEMALE') { return 'female'; }
    if (code === 'O' || code === 'OTHER') { return 'other'; }
    return 'unknown';
}

// Unit cleanup: map common analyzer spellings to UCUM codes.
function normalizeUnit(unit) {
    unit = trim(unit);
    var map = {
        'MG/DL': 'mg/dL', 'mg/dl': 'mg/dL',
        'MMOL/L': 'mmol/L', 'mmol/l': 'mmol/L',
        'MEQ/L': 'meq/L', 'G/DL': 'g/dL', 'g/dl': 'g/dL',
        'U/L': 'U/L', 'IU/L': '[iU]/L'
    };
    return map[unit] || unit;
}

function fail(message) {
    channelMap.put('errorMessage', message);
    throw message;
}

// ---------------------------------------------------------------- validate
var messageType = field(msg['MSH'], 'MSH.9', 'MSH.9.1');
var trigger = field(msg['MSH'], 'MSH.9', 'MSH.9.2');
if (messageType !== 'ORU' || trigger !== 'R01') {
    fail('Unsupported message type ' + messageType + '^' + trigger + '; expected ORU^R01');
}

var controlId = field(msg['MSH'], 'MSH.10', 'MSH.10.1');
var messageTime = hl7DtmToFhir(field(msg['MSH'], 'MSH.7', 'MSH.7.1'));

if (!msg['PID'] || msg['PID'].length() === 0) { fail('Missing PID segment'); }
var pid = msg['PID'][0];
var mrn = field(pid, 'PID.3', 'PID.3.1');
var family = titleCase(field(pid, 'PID.5', 'PID.5.1'));
var given = titleCase(field(pid, 'PID.5', 'PID.5.2'));
if (!mrn) { fail('Missing patient identifier PID-3'); }
if (!family && !given) { fail('Missing patient name PID-5'); }

if (!msg['OBR'] || msg['OBR'].length() === 0) { fail('Missing OBR segment'); }
var obr = msg['OBR'][0];
var placer = field(obr, 'OBR.2', 'OBR.2.1');
var filler = field(obr, 'OBR.3', 'OBR.3.1');
if (!filler && !placer) { fail('Missing order number OBR-2/OBR-3'); }
var orderKey = filler || placer;
var obrCode = field(obr, 'OBR.4', 'OBR.4.1');
var obrDisplay = field(obr, 'OBR.4', 'OBR.4.2');
var obrTime = hl7DtmToFhir(field(obr, 'OBR.7', 'OBR.7.1')) || messageTime;
var obrStatusRaw = field(obr, 'OBR.25', 'OBR.25.1').toUpperCase();

if (!msg['OBX'] || msg['OBX'].length() === 0) { fail('No OBX result segments'); }

// ------------------------------------------------------------------ Patient
var patientId = sanitizeId('pat-' + mrn);
var patient = {
    resourceType: 'Patient',
    id: patientId,
    identifier: [{
        use: 'usual',
        type: {
            coding: [{
                system: 'http://terminology.hl7.org/CodeSystem/v2-0203',
                code: 'MR', display: 'Medical record number'
            }]
        },
        system: 'urn:sim-hospital:mrn',
        value: mrn
    }],
    active: true,
    name: [{ use: 'official', family: family, given: given ? [given] : [] }],
    gender: normalizeSex(field(pid, 'PID.8', 'PID.8.1'))
};
var birthDate = hl7DateToFhir(field(pid, 'PID.7', 'PID.7.1'));
if (birthDate) { patient.birthDate = birthDate; }

// ------------------------------------------------------------- Observations
var observations = [];
var seenObx = {};   // duplicate-OBX guard: same code+value+time sent twice
for (var i = 0; i < msg['OBX'].length(); i++) {
    var obx = msg['OBX'][i];
    var valueType = field(obx, 'OBX.2', 'OBX.2.1').toUpperCase();
    var code = field(obx, 'OBX.3', 'OBX.3.1');
    var display = field(obx, 'OBX.3', 'OBX.3.2');
    var codeSystem = field(obx, 'OBX.3', 'OBX.3.3').toUpperCase();
    var rawValue = field(obx, 'OBX.5', 'OBX.5.1');
    if (!code || rawValue === '') {
        logger.warn('Skipping empty OBX at position ' + (i + 1));
        continue;
    }
    var dedupeKey = code + '|' + rawValue + '|' + field(obx, 'OBX.14', 'OBX.14.1');
    if (seenObx[dedupeKey]) {
        logger.warn('Skipping duplicate OBX ' + code);
        continue;
    }
    seenObx[dedupeKey] = true;

    var statusRaw = field(obx, 'OBX.11', 'OBX.11.1').toUpperCase();
    var status = 'final';
    if (statusRaw === 'P') { status = 'preliminary'; }
    else if (statusRaw === 'C') { status = 'corrected'; }
    else if (statusRaw === 'X') { status = 'cancelled'; }

    var obsId = sanitizeId('obs-' + hash8(mrn + '|' + orderKey + '|' + code));
    var observation = {
        resourceType: 'Observation',
        id: obsId,
        identifier: [{ system: 'urn:sim-lab:result', value: orderKey + '-' + code }],
        status: status,
        category: [{
            coding: [{
                system: 'http://terminology.hl7.org/CodeSystem/observation-category',
                code: 'laboratory', display: 'Laboratory'
            }]
        }],
        code: {
            coding: [{
                system: (codeSystem === 'LN' || codeSystem === 'LOINC')
                    ? 'http://loinc.org' : 'urn:local-codes',
                code: code,
                display: display
            }],
            text: display
        },
        subject: { reference: 'Patient/' + patientId },
        effectiveDateTime: hl7DtmToFhir(field(obx, 'OBX.14', 'OBX.14.1')) || obrTime
    };

    var unit = normalizeUnit(field(obx, 'OBX.6', 'OBX.6.1'));
    if (valueType === 'NM' || valueType === 'SN') {
        var numeric = parseFloat(rawValue);
        if (isNaN(numeric)) {
            fail('OBX ' + code + ' declared numeric but value is "' + rawValue + '"');
        }
        observation.valueQuantity = {
            value: numeric,
            unit: unit,
            system: 'http://unitsofmeasure.org',
            code: unit
        };
    } else {
        observation.valueString = rawValue;
    }

    // OBX-7 reference range, e.g. "70-99" or "3.5-5.1"
    var rangeText = field(obx, 'OBX.7', 'OBX.7.1');
    var rangeMatch = rangeText.match(/^(-?[\d.]+)\s*-\s*(-?[\d.]+)$/);
    if (rangeMatch && unit) {
        observation.referenceRange = [{
            low: { value: parseFloat(rangeMatch[1]), unit: unit,
                   system: 'http://unitsofmeasure.org', code: unit },
            high: { value: parseFloat(rangeMatch[2]), unit: unit,
                    system: 'http://unitsofmeasure.org', code: unit },
            text: rangeText + ' ' + unit
        }];
    }

    // OBX-8 abnormal flag -> FHIR interpretation
    var flag = field(obx, 'OBX.8', 'OBX.8.1').toUpperCase();
    var flagMap = {
        'H': ['H', 'High'], 'L': ['L', 'Low'],
        'HH': ['HH', 'Critical high'], 'LL': ['LL', 'Critical low'],
        'N': ['N', 'Normal'], 'A': ['A', 'Abnormal']
    };
    if (flagMap[flag]) {
        observation.interpretation = [{
            coding: [{
                system: 'http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation',
                code: flagMap[flag][0], display: flagMap[flag][1]
            }]
        }];
    }
    observations.push(observation);
}

if (observations.length === 0) { fail('All OBX segments were empty or duplicate'); }

// ----------------------------------------------------------- DiagnosticReport
var reportId = sanitizeId('rpt-' + hash8(mrn + '|' + orderKey));
var reportStatus = 'final';
if (obrStatusRaw === 'P') { reportStatus = 'preliminary'; }
else if (obrStatusRaw === 'C') { reportStatus = 'corrected'; }
else if (obrStatusRaw === 'X') { reportStatus = 'cancelled'; }

var resultRefs = [];
for (var j = 0; j < observations.length; j++) {
    resultRefs.push({ reference: 'Observation/' + observations[j].id });
}
var report = {
    resourceType: 'DiagnosticReport',
    id: reportId,
    identifier: [{ system: 'urn:sim-lab:filler-order', value: orderKey }],
    status: reportStatus,
    category: [{
        coding: [{
            system: 'http://terminology.hl7.org/CodeSystem/v2-0074',
            code: 'LAB', display: 'Laboratory'
        }]
    }],
    code: {
        coding: [{ system: 'http://loinc.org', code: obrCode || '11502-2',
                   display: obrDisplay || 'Laboratory report' }],
        text: obrDisplay || 'Laboratory report'
    },
    subject: { reference: 'Patient/' + patientId },
    effectiveDateTime: obrTime,
    issued: messageTime,
    result: resultRefs
};

// ------------------------------------------------------------------- Bundle
function putEntry(resource) {
    return {
        fullUrl: resource.resourceType + '/' + resource.id,
        resource: resource,
        request: { method: 'PUT', url: resource.resourceType + '/' + resource.id }
    };
}

var bundle = {
    resourceType: 'Bundle',
    type: 'transaction',
    timestamp: messageTime,
    entry: [putEntry(patient), putEntry(report)]
};
for (var k = 0; k < observations.length; k++) {
    bundle.entry.push(putEntry(observations[k]));
}

channelMap.put('patientMrn', mrn);
channelMap.put('controlId', controlId);
channelMap.put('observationCount', observations.length);
logger.info('ORU^R01 ' + controlId + ' -> FHIR Bundle: Patient/' + patientId +
            ', DiagnosticReport/' + reportId + ', ' + observations.length +
            ' Observation(s)');

msg = JSON.stringify(bundle);
