// Run alongside the converter with ZHC 26.125.0 installed; no broker or radio.
import assert from 'node:assert/strict';
import definition from './ufo-r4z-learn-stop.mjs';
import {fzZosung} from 'zigbee-herdsman-converters/lib/zosung';
import {addExternalDefinition, findByDevice, removeExternalDefinitions} from 'zigbee-herdsman-converters';

assert.deepEqual(definition.fingerprint, [{modelID: 'TS1201', manufacturerName: '_TZ3290_gnl5a6a5xvql7c2a'}]);
assert.equal(definition.zigbeeModel, undefined); // never capture every TS1201
assert.equal(definition.extend.length, 2);
assert.deepEqual(definition.toZigbee[0].key, ['ir_code_to_send', 'ir_emitter']);
assert.deepEqual(definition.fromZigbee.slice(0, 3), ['00', '01', '02'].map(n => fzZosung[`zosung_send_ir_code_${n}`]));
assert.equal(definition.fromZigbee[4], fzZosung.zosung_send_ir_code_04);
assert.deepEqual(definition.fromZigbee.map(c => c.type),
    ['00', '01', '02', '03Resp', '04', '05Resp'].map(n => [`commandZosungSendIRCode${n}`]));
assert.deepEqual(definition.exposes.map(e => e.property),
    ['learn_ir_code', 'learned_ir_code', 'learned_ir_timings', 'ir_code_to_send', 'ir_emitter', 'auto_rearm_after_rx']);
const sendIR = definition.toZigbee.find(c => c.key.includes('ir_code_to_send'));
const learn = definition.toZigbee.find(c => c.key.includes('learn_ir_code'));
const autoRearm = definition.toZigbee.find(c => c.key.includes('auto_rearm_after_rx'));

class Endpoint {
    constructor(ieee = '0x00124b0000000001') {
        this.deviceIeeeAddress = ieee;
        this.ID = 1;
        this.commands = [];
    }
    getDevice() { return {modelID: 'TS1201'}; }
    async command(...args) { this.commands.push(args); }
}

const epLearn = new Endpoint('0x00124b0000000002');
for (const value of ['ON', 'OFF', 'ON']) await learn.convertSet(epLearn, 'learn_ir_code', value);
assert.deepEqual(epLearn.commands.map(([cluster, command, payload, options]) => {
    assert(Buffer.isBuffer(payload.data));
    assert.equal(cluster, 'zosungIRControl');
    assert.equal(command, 'zosungControlIRCommand00');
    assert.deepEqual(options, {disableDefaultResponse: true});
    return payload.data.toString();
}), ['{"study":0}', '{"study":1}', '{"study":0}']);
for (const bad of [null, undefined, true, false, 0, 1, '', 'off', 'TOGGLE', {}]) {
    await assert.rejects(learn.convertSet(epLearn, 'learn_ir_code', bad), /requires ON or OFF/);
    await assert.rejects(autoRearm.convertSet(epLearn, 'auto_rearm_after_rx', bad), /requires ON or OFF/);
}
assert.equal(epLearn.commands.length, 3);
let attempts = 0;
const epFail = new Endpoint('0x00124b0000000003');
epFail.command = async () => {
    attempts++;
    throw new Error('transport failed');
};
await assert.rejects(learn.convertSet(epFail, 'learn_ir_code', 'OFF'), /transport failed/);
assert.equal(attempts, 1);

const endpoint = new Endpoint();
const msg = (data) => ({endpoint, data});
const rx00 = fzZosung.zosung_send_ir_code_00;
const rx03 = definition.fromZigbee[3];
const rx05 = definition.fromZigbee[5];
const call = (converter, data, publish = () => {}) => converter.convert(null, msg(data), publish, {}, {});
await call(rx00, {seq: 7, length: 5, unk1: 0, unk2: 0, unk3: 0, cmd: 0, unk4: 0});
const requests = () => endpoint.commands.filter(([, command]) => command === 'zosungSendIRCode02');
const studyCmds = () => endpoint.commands
    .filter(([, command]) => command === 'zosungControlIRCommand00')
    .map(([, , payload]) => JSON.parse(payload.data.toString()).study);

await call(rx03, {seq: 7, position: 0, msgpart: Buffer.from([3, 100]), msgpartcrc: 103});
assert.equal(requests().at(-1)[2].position, 2);
await call(rx03, {seq: 7, position: 0, msgpart: Buffer.from([3, 100]), msgpartcrc: 103});
assert.equal(requests().at(-1)[2].position, 2); // duplicate: request the missing offset
await call(rx03, {seq: 7, position: 4, msgpart: Buffer.from([0]), msgpartcrc: 0});
assert.equal(requests().at(-1)[2].position, 2); // out of order
await call(rx03, {seq: 7, position: 2, msgpart: Buffer.from([0]), msgpartcrc: 1});
assert.equal(requests().at(-1)[2].position, 2); // bad CRC
assert.equal(await call(rx05, {seq: 7, zero: 0}), undefined);
assert.equal(requests().at(-1)[2].position, 2); // early finish cannot publish a partial frame
await call(rx03, {seq: 7, position: 2, msgpart: Buffer.from([0, 200, 0]), msgpartcrc: 200});
// Default (auto_rearm_after_rx unset/OFF): upstream {study: 1} sent on Code05
const learned = await call(rx05, {seq: 7, zero: 0});
assert.deepEqual(learned.learned_ir_timings.timings, [100, -200]);
assert.equal(learned.learned_ir_code, Buffer.from([3, 100, 0, 200, 0]).toString('base64'));
assert.deepEqual(studyCmds(), [1]);

// Opt-in Tier 2: auto_rearm_after_rx=ON + learn_ir_code=ON sends study:0 on Code05
const resOn = await autoRearm.convertSet(endpoint, 'auto_rearm_after_rx', 'ON');
assert.deepEqual(resOn, {state: {auto_rearm_after_rx: 'ON'}});
await learn.convertSet(endpoint, 'learn_ir_code', 'ON');
const beforeRearm = studyCmds().length;
await call(rx00, {seq: 8, length: 5, unk1: 0, unk2: 0, unk3: 0, cmd: 0, unk4: 0});
await call(rx03, {seq: 8, position: 0, msgpart: Buffer.from([3, 100, 0, 200, 0]), msgpartcrc: 47});
const learned2 = await call(rx05, {seq: 8, zero: 0});
assert.deepEqual(learned2.learned_ir_timings.timings, [100, -200]);
assert.deepEqual(studyCmds().slice(beforeRearm), [0]);

// learn_ir_code=OFF clears armed flag -> next finishReceive sends study:1, not study:0
await learn.convertSet(endpoint, 'learn_ir_code', 'OFF');
const afterOff = studyCmds().length;
await call(rx00, {seq: 9, length: 5, unk1: 0, unk2: 0, unk3: 0, cmd: 0, unk4: 0});
await call(rx03, {seq: 9, position: 0, msgpart: Buffer.from([3, 100, 0, 200, 0]), msgpartcrc: 47});
await call(rx05, {seq: 9, zero: 0});
assert.deepEqual(studyCmds().slice(afterOff), [1]);

// Re-arm, then TX via sendIR clears armed flag -> next finishReceive sends study:1
await learn.convertSet(endpoint, 'learn_ir_code', 'ON');
const origCmd = endpoint.command.bind(endpoint);
endpoint.command = async (cluster, cmd, data, opts) => {
    await origCmd(cluster, cmd, data, opts);
    if (cluster === 'zosungIRTransmit' && cmd === 'zosungSendIRCode00') {
        queueMicrotask(async () => {
            await call(fzZosung.zosung_send_ir_code_02, {seq: data.seq, position: 0});
            await call(fzZosung.zosung_send_ir_code_04, {seq: data.seq, zero0: 0, zero1: 0});
        });
    }
};
await sendIR.convertSet(endpoint, 'ir_emitter', {modulation: 38000, timings: [100, -200, 300]});
endpoint.command = origCmd;
const afterTx = studyCmds().length;
await call(rx00, {seq: 10, length: 5, unk1: 0, unk2: 0, unk3: 0, cmd: 0, unk4: 0});
await call(rx03, {seq: 10, position: 0, msgpart: Buffer.from([3, 100, 0, 200, 0]), msgpartcrc: 47});
await call(rx05, {seq: 10, zero: 0});
assert.deepEqual(studyCmds().slice(afterTx), [1]);

// auto_rearm_after_rx=OFF disables opt-in even while armed
await learn.convertSet(endpoint, 'learn_ir_code', 'ON');
const resOff = await autoRearm.convertSet(endpoint, 'auto_rearm_after_rx', 'OFF');
assert.deepEqual(resOff, {state: {auto_rearm_after_rx: 'OFF'}});
const afterOptOff = studyCmds().length;
await call(rx00, {seq: 11, length: 5, unk1: 0, unk2: 0, unk3: 0, cmd: 0, unk4: 0});
await call(rx03, {seq: 11, position: 0, msgpart: Buffer.from([3, 100, 0, 200, 0]), msgpartcrc: 47});
await call(rx05, {seq: 11, zero: 0});
assert.deepEqual(studyCmds().slice(afterOptOff), [1]);

// Exercise actual package validation, extension processing and fingerprint lookup.
addExternalDefinition({...definition, externalConverterName: 'ufo-r4z-learn-stop.mjs'});
const device = {modelID: 'TS1201', manufacturerName: '_TZ3290_gnl5a6a5xvql7c2a', type: 'Router', endpoints: []};
const selected = await findByDevice(device);
assert.equal(selected.description, definition.description);
assert.equal(selected.toZigbee.find(c => c.key.includes('learn_ir_code')), learn);
assert.equal(selected.toZigbee.find(c => c.key.includes('auto_rearm_after_rx')), autoRearm);
const other = await findByDevice({...device, manufacturerName: '_TZ3290_rlkmy85q4pzoxobl'});
assert.notEqual(other.description, definition.description);
removeExternalDefinitions('ufo-r4z-learn-stop.mjs');
console.log('PASS: ZHC 26.125.0 RX/TX/exposes; ON/OFF/ON; recovery; opt-in auto_rearm_after_rx + OFF/TX interlock');
console.log('PASS: ZHC external definition validation and fingerprint isolation');
