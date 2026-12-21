'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const zlib = require('node:zlib');

const source = fs.readFileSync(path.join(__dirname, '..', 'web', 'quality-upload-package.js'), 'utf8');
const context = vm.createContext({ ArrayBuffer, Uint8Array, DataView, TextDecoder });
vm.runInContext(source, context);
const compact = input => context.compactQualityWorkbook(
  Buffer.isBuffer(input) ? input.buffer.slice(input.byteOffset, input.byteOffset + input.length) : input,
);

function crc32(bytes) {
  let crc = 0xffffffff;
  for (const byte of bytes) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function zip(entries, { comment = Buffer.alloc(0), reverseCentral = false } = {}) {
  const localParts = [];
  const centralParts = [];
  let offset = 0;
  for (const entry of entries) {
    const name = Buffer.from(entry.name);
    const data = Buffer.from(entry.data);
    const method = entry.method ?? 8;
    const compressed = method === 8 ? zlib.deflateRawSync(data) : data;
    const flags = 0x0800 | (entry.descriptor ? 8 : 0);
    const extra = entry.extra ?? Buffer.alloc(0);
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50);
    local.writeUInt16LE(20, 4);
    local.writeUInt16LE(flags, 6);
    local.writeUInt16LE(method, 8);
    if (!entry.descriptor) {
      local.writeUInt32LE(crc32(data), 14);
      local.writeUInt32LE(compressed.length, 18);
      local.writeUInt32LE(data.length, 22);
    }
    local.writeUInt16LE(name.length, 26);
    local.writeUInt16LE(extra.length, 28);
    const descriptor = Buffer.alloc(entry.descriptor ? (entry.descriptor === 'signed' ? 16 : 12) : 0);
    if (entry.descriptor) {
      const begin = descriptor.length === 16 ? 4 : 0;
      if (begin) descriptor.writeUInt32LE(0x08074b50);
      descriptor.writeUInt32LE(crc32(data), begin);
      descriptor.writeUInt32LE(compressed.length, begin + 4);
      descriptor.writeUInt32LE(data.length, begin + 8);
    }
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50);
    central.writeUInt16LE(20, 4);
    central.writeUInt16LE(20, 6);
    central.writeUInt16LE(flags, 8);
    central.writeUInt16LE(method, 10);
    central.writeUInt32LE(crc32(data), 16);
    central.writeUInt32LE(compressed.length, 20);
    central.writeUInt32LE(data.length, 24);
    central.writeUInt16LE(name.length, 28);
    central.writeUInt16LE(extra.length, 30);
    central.writeUInt32LE(offset, 42);
    localParts.push(local, name, extra, compressed, descriptor);
    centralParts.push(Buffer.concat([central, name, extra]));
    offset += local.length + name.length + extra.length + compressed.length + descriptor.length;
  }
  if (reverseCentral) centralParts.reverse();
  const central = Buffer.concat(centralParts);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(entries.length, 8);
  end.writeUInt16LE(entries.length, 10);
  end.writeUInt32LE(central.length, 12);
  end.writeUInt32LE(offset, 16);
  end.writeUInt16LE(comment.length, 20);
  return Buffer.concat([...localParts, central, end, comment]);
}

function parts() {
  return [
    { name: '[Content_Types].xml', data: '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/></Types>' },
    { name: '_rels/.rels', data: '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>' },
    { name: 'xl/workbook.xml', data: '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="生产单" sheetId="1" r:id="rId1"/></sheets></workbook>' },
    { name: 'xl/_rels/workbook.xml.rels', data: '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>' },
    { name: 'xl/worksheets/sheet1.xml', data: '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>产品名称：霸王龙 &amp; 原样内容</t></is></c></row></sheetData></worksheet>' },
    { name: 'xl/media/image1.png', data: Buffer.from(Array.from({ length: 4096 }, (_, index) => index * 31 % 251)), method: 0 },
    { name: 'xl/printerSettings/printerSettings1.bin', data: 'synthetic printer settings', method: 0 },
  ];
}

function readEntries(input) {
  const bytes = Buffer.from(input);
  const end = bytes.length - 22;
  let cursor = bytes.readUInt32LE(end + 16);
  const result = [];
  for (let index = 0; index < bytes.readUInt16LE(end + 10); index += 1) {
    assert.equal(bytes.readUInt32LE(cursor), 0x02014b50);
    const nameLength = bytes.readUInt16LE(cursor + 28);
    const local = bytes.readUInt32LE(cursor + 42);
    const dataOffset = local + 30 + bytes.readUInt16LE(local + 26) + bytes.readUInt16LE(local + 28);
    const name = bytes.subarray(cursor + 46, cursor + 46 + nameLength);
    const compressed = bytes.subarray(dataOffset, dataOffset + bytes.readUInt32LE(cursor + 20));
    const method = bytes.readUInt16LE(cursor + 10);
    result.push({ name, compressed, data: method === 8 ? zlib.inflateRawSync(compressed) : compressed,
      flags: bytes.readUInt16LE(cursor + 8), local, central: cursor });
    cursor += 46 + nameLength + bytes.readUInt16LE(cursor + 30) + bytes.readUInt16LE(cursor + 32);
  }
  return result;
}

test('精简规范 XLSX，保留 XML/关系文件名、单元格及压缩字节，原件不变', () => {
  const input = zip(parts());
  const original = Buffer.from(input);
  const output = compact(input);
  assert.ok(output instanceof Uint8Array);
  assert.ok(output.length < input.length - 4000);
  assert.deepEqual(input, original);
  const expected = readEntries(input).filter(entry => /\.(xml|rels)$/i.test(entry.name.toString()));
  const actual = readEntries(output);
  assert.equal(actual.length, expected.length);
  for (let index = 0; index < actual.length; index += 1) {
    assert.deepEqual(actual[index].name, expected[index].name);
    assert.deepEqual(actual[index].compressed, expected[index].compressed);
    assert.deepEqual(actual[index].data, expected[index].data);
    assert.equal(crc32(actual[index].data), Buffer.from(output).readUInt32LE(actual[index].central + 16));
  }
});

for (const descriptor of ['signed', 'unsigned']) {
  test(`支持 ${descriptor} data descriptor，清除位 3 并重写尺寸和 CRC`, () => {
    const input = zip(parts().map(entry => ({ ...entry, descriptor })), { reverseCentral: true });
    const output = compact(input);
    assert.ok(output);
    for (const entry of readEntries(output)) {
      const bytes = Buffer.from(output);
      assert.equal(entry.flags & 8, 0);
      assert.equal(bytes.readUInt16LE(entry.local + 6) & 8, 0);
      assert.equal(bytes.readUInt32LE(entry.local + 14), crc32(entry.data));
      assert.equal(bytes.readUInt32LE(entry.local + 18), entry.compressed.length);
      assert.equal(bytes.readUInt32LE(entry.local + 22), entry.data.length);
    }
  });
}

test('保留 UTF-8 XML 文件名原字节并舍弃合法 ZIP 注释和额外字段', () => {
  const extra = Buffer.from([0x55, 0x54, 1, 0, 0]);
  const input = zip([...parts(), { name: 'customXml/中文.XML', data: '<原样>测试</原样>', extra }],
    { comment: Buffer.from('synthetic archive comment') });
  const output = compact(input);
  assert.ok(output);
  assert.ok(readEntries(output).some(entry => entry.name.equals(Buffer.from('customXml/中文.XML'))));
  assert.equal(Buffer.from(output).readUInt16LE(output.length - 2), 0);
});

test('无可省略部件、输入类型错误和截断包回退原件', () => {
  assert.equal(compact(zip(parts().filter(entry => /\.(xml|rels)$/.test(entry.name)))), null);
  assert.equal(compact(new Uint8Array(22)), null);
  assert.equal(compact(null), null);
  assert.equal(compact(new ArrayBuffer(0)), null);
  const input = zip(parts());
  for (const length of [1, 21, 30, input.length - 1]) assert.equal(compact(input.subarray(0, length)), null);
});

test('宏、重复部件和不安全部件路径回退原件，保留服务器拒绝语义', () => {
  for (const name of ['xl/vbaProject.bin', 'XL/VBAPROJECT.BIN', '../hidden.bin', '/hidden.bin', 'xl\\hidden.bin', 'xl/workbook.xml']) {
    assert.equal(compact(zip([...parts(), { name, data: 'synthetic' }])), null, name);
  }
});

test('拒绝 ZIP64、多卷、加密和不支持的压缩方法，即使异常部件会被省略', () => {
  const variants = [
    (bytes, central, end) => bytes.writeUInt32LE(0xffffffff, end + 16),
    (bytes, central, end) => bytes.writeUInt16LE(0xffff, end + 10),
    (bytes, central, end) => bytes.writeUInt16LE(1, end + 4),
    (bytes, central, end) => bytes.writeUInt16LE(1, end + 6),
    (bytes, central) => bytes.writeUInt16LE(1, central + 34),
    (bytes, central) => bytes.writeUInt16LE(45, central + 6),
    (bytes, central) => bytes.writeUInt32LE(0xffffffff, central + 20),
    (bytes, central) => bytes.writeUInt16LE(0x0801, central + 8),
    (bytes, central) => bytes.writeUInt16LE(12, central + 10),
  ];
  for (const mutate of variants) {
    const bytes = zip(parts());
    const end = bytes.length - 22;
    mutate(bytes, bytes.readUInt32LE(end + 16), end);
    assert.equal(compact(bytes), null);
  }
  for (const extra of [Buffer.from([1, 0, 0, 0]), Buffer.from([1, 0x99, 0, 0])]) {
    assert.equal(compact(zip(parts().map(entry => ({ ...entry, extra })))), null);
  }
  const encryptedMedia = zip(parts());
  const media = readEntries(encryptedMedia).find(entry => entry.name.toString().endsWith('.png'));
  encryptedMedia.writeUInt16LE(0x0801, media.central + 8);
  assert.equal(compact(encryptedMedia), null);
});

test('拒绝损坏目录、本地头不一致、重叠偏移、异常额外字段和错误 descriptor', () => {
  const variants = [
    bytes => bytes.writeUInt32LE(0, bytes.readUInt32LE(bytes.length - 6)),
    bytes => bytes.writeUInt32LE(1, bytes.length - 10),
    bytes => bytes.writeUInt16LE(0, 6),
    bytes => bytes.writeUInt32LE(0, 14),
    bytes => bytes.writeUInt32LE(bytes.length, 18),
    bytes => bytes.writeUInt16LE(0xffff, 28),
    bytes => { const entries = readEntries(bytes); bytes.writeUInt32LE(0, entries[1].central + 42); },
  ];
  for (const mutate of variants) {
    const bytes = zip(parts());
    mutate(bytes);
    assert.equal(compact(bytes), null);
  }
  assert.equal(compact(zip(parts().map(entry => ({ ...entry, extra: Buffer.from([2, 0, 8, 0, 1]) })))), null);
  const descriptor = zip(parts().map(entry => ({ ...entry, descriptor: 'signed' })));
  const first = readEntries(descriptor)[0];
  descriptor.writeUInt32LE(0, first.local + 30 + first.name.length + first.compressed.length + 4);
  assert.equal(compact(descriptor), null);
});
