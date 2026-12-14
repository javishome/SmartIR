// G1 override for Z2M 2.14.3 / zigbee-herdsman-converters 26.125.0.
// Based on upstream Tuya IR definition (MIT):
// https://github.com/Koenkk/zigbee-herdsman-converters/blob/v26.125.0/src/devices/tuya.ts
import {fzZosung, tzZosung, presetsZosung as e, zosungExtend} from 'zigbee-herdsman-converters/lib/zosung';
import * as exposes from 'zigbee-herdsman-converters/lib/exposes';
import * as globalStore from 'zigbee-herdsman-converters/lib/store';

const ea = exposes.access;
const ep = exposes.presets;

const requestPart = (endpoint, seq, position) => endpoint.command(
    'zosungIRTransmit', 'zosungSendIRCode02', {seq, position, maxlen: 0x38},
    {disableDefaultResponse: true});

const sendStudy = (endpoint, study) => endpoint.command(
    'zosungIRControl', 'zosungControlIRCommand00',
    {data: Buffer.from(JSON.stringify({study}))},
    {disableDefaultResponse: true});

const isAutoRearmActive = (endpoint) => (
    globalStore.getValue(endpoint, 'javisAutoRearm') === true
    && globalStore.getValue(endpoint, 'javisArmed') === true
);

const transfer = (msg) => {
    const info = globalStore.getValue(msg.endpoint, 'irMessageInfo');
    return info?.seq === msg.data.seq && Buffer.isBuffer(info.data?.buf) ? info.data : undefined;
};

// ZHC advances its receive offset before Zigbee retries can arrive.
// Ask for the missing offset again instead of abandoning the whole learned frame.
const receivePart = {
    ...fzZosung.zosung_send_ir_code_03,
    convert: async (...args) => {
        const msg = args[1];
        const current = transfer(msg);
        if (!current) return;
        const part = msg.data.msgpart;
        const crc = Buffer.isBuffer(part) ? [...part].reduce((sum, byte) => sum + byte, 0) % 0x100 : -1;
        if (msg.data.position !== current.position || crc !== msg.data.msgpartcrc) {
            await requestPart(msg.endpoint, msg.data.seq, current.position);
            return;
        }
        return fzZosung.zosung_send_ir_code_03.convert(...args);
    },
};

// Upstream publishes a zero-filled partial buffer when Code05 arrives early.
// When opt-in auto_rearm_after_rx is ON and endpoint is armed, replace upstream
// {study: 1} with {study: 0} directly so Z2M re-arms without HA roundtrip delay.
const finishReceive = {
    ...fzZosung.zosung_send_ir_code_05,
    convert: async (...args) => {
        const msg = args[1];
        const current = transfer(msg);
        if (!current) return;
        if (current.position !== current.buf.length) {
            await requestPart(msg.endpoint, msg.data.seq, current.position);
            return;
        }
        if (!isAutoRearmActive(msg.endpoint)) {
            return fzZosung.zosung_send_ir_code_05.convert(...args);
        }
        const epObj = msg.endpoint;
        const hadOwn = Object.prototype.hasOwnProperty.call(epObj, 'command');
        const origCommand = epObj.command;
        let intercepted = false;
        epObj.command = async (cluster, cmd, payload, options) => {
            if (!intercepted && cluster === 'zosungIRControl' && cmd === 'zosungControlIRCommand00'
                    && isAutoRearmActive(epObj)) {
                intercepted = true;
                return origCommand.call(
                    epObj,
                    'zosungIRControl',
                    'zosungControlIRCommand00',
                    {data: Buffer.from(JSON.stringify({study: 0}))},
                    {disableDefaultResponse: true},
                );
            }
            return origCommand.call(epObj, cluster, cmd, payload, options);
        };
        try {
            return await fzZosung.zosung_send_ir_code_05.convert(...args);
        } finally {
            if (hadOwn) epObj.command = origCommand;
            else delete epObj.command;
        }
    },
};

const learn = {
    key: ['learn_ir_code'],
    convertSet: async (entity, key, value) => {
        if (value !== 'ON' && value !== 'OFF') throw new Error('learn_ir_code requires ON or OFF');
        if (value === 'OFF') {
            globalStore.putValue(entity, 'javisArmed', false);
            await sendStudy(entity, 1);
            return;
        }
        await sendStudy(entity, 0);
        globalStore.putValue(entity, 'javisArmed', true);
    },
};

const autoRearm = {
    key: ['auto_rearm_after_rx'],
    convertSet: async (entity, key, value) => {
        if (value !== 'ON' && value !== 'OFF') throw new Error('auto_rearm_after_rx requires ON or OFF');
        globalStore.putValue(entity, 'javisAutoRearm', value === 'ON');
        return {state: {auto_rearm_after_rx: value}};
    },
};

const sendIR = {
    ...tzZosung.zosung_ir_code_to_send,
    convertSet: async (entity, key, value, meta) => {
        globalStore.putValue(entity, 'javisArmed', false);
        return tzZosung.zosung_ir_code_to_send.convertSet(entity, key, value, meta);
    },
};

export default {
    fingerprint: [{modelID: 'TS1201', manufacturerName: '_TZ3290_gnl5a6a5xvql7c2a'}],
    model: 'UFO-R4Z',
    vendor: 'Tuya',
    description: 'Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)',
    extend: [zosungExtend.addZosungIRTransmitCluster(), zosungExtend.addZosungIRControlCluster()],
    fromZigbee: [
        fzZosung.zosung_send_ir_code_00,
        fzZosung.zosung_send_ir_code_01,
        fzZosung.zosung_send_ir_code_02,
        receivePart,
        fzZosung.zosung_send_ir_code_04,
        finishReceive,
    ],
    toZigbee: [sendIR, learn, autoRearm],
    exposes: [
        e.learn_ir_code(),
        e.learned_ir_code(),
        e.learned_ir_timings(),
        e.ir_code_to_send(),
        e.ir_emitter(),
        ep.binary('auto_rearm_after_rx', ea.STATE_SET, 'ON', 'OFF')
            .withDescription('Opt-in: re-arm learning immediately after Code05 (default OFF)'),
    ],
};
