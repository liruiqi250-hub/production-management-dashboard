'use strict';

/**
 * 为独立质检读单上传保留 XLSX 的 XML/关系部件，原样复制其压缩数据。
 * 输入 ArrayBuffer，成功时返回较小的 Uint8Array；不支持或结构异常时返回 null，
 * 调用方应继续上传原件。函数不解压、不修改单元格，也不修改输入缓冲区。
 * 压缩数据的 CRC、XML 内容及 48 MB XML 限额仍由服务器检查。
 */
function compactQualityWorkbook(buffer) {
  try {
    if (Object.prototype.toString.call(buffer) !== '[object ArrayBuffer]' ||
        buffer.byteLength < 22 || buffer.byteLength > 100_000_000) return null;
    const bytes = new Uint8Array(buffer);
    const view = new DataView(buffer);
    const u16 = offset => view.getUint16(offset, true);
    const u32 = offset => view.getUint32(offset, true);
    const has = (offset, length, limit = bytes.length) =>
      Number.isSafeInteger(offset) && Number.isSafeInteger(length) &&
      offset >= 0 && length >= 0 && offset <= limit && length <= limit - offset;
    const equal = (first, second, length) => {
      for (let index = 0; index < length; index += 1) {
        if (bytes[first + index] !== bytes[second + index]) return false;
      }
      return true;
    };
    const validExtra = (offset, length) => {
      const end = offset + length;
      while (offset < end) {
        if (!has(offset, 4, end)) return false;
        const kind = u16(offset);
        const size = u16(offset + 2);
        if (kind === 0x0001 || kind === 0x9901 || !has(offset + 4, size, end)) return false;
        offset += 4 + size;
      }
      return offset === end;
    };

    // EOCD 后只允许它声明的 ZIP 注释，不猜测截断文件或自解压包的偏移。
    let end = -1;
    const firstCandidate = Math.max(0, bytes.length - 22 - 0xffff);
    for (let offset = bytes.length - 22; offset >= firstCandidate; offset -= 1) {
      if (u32(offset) === 0x06054b50 && offset + 22 + u16(offset + 20) === bytes.length) {
        end = offset;
        break;
      }
    }
    if (end < 0 || u16(end + 4) || u16(end + 6) ||
        (end >= 20 && u32(end - 20) === 0x07064b50)) return null;
    const count = u16(end + 10);
    const centralSize = u32(end + 12);
    const centralOffset = u32(end + 16);
    if (!count || count > 2000 || u16(end + 8) !== count ||
        centralSize === 0xffffffff || centralOffset === 0xffffffff ||
        !has(centralOffset, centralSize, end) || centralOffset + centralSize !== end) return null;

    const entries = [];
    const names = new Set();
    let originalExpanded = 0;
    let cursor = centralOffset;
    let outputSize = 22;
    let keptCount = 0;
    for (let index = 0; index < count; index += 1) {
      if (!has(cursor, 46, end) || u32(cursor) !== 0x02014b50) return null;
      const flags = u16(cursor + 8);
      const method = u16(cursor + 10);
      const compressed = u32(cursor + 20);
      const expanded = u32(cursor + 24);
      const nameLength = u16(cursor + 28);
      const extraLength = u16(cursor + 30);
      const commentLength = u16(cursor + 32);
      const localOffset = u32(cursor + 42);
      const centralLength = 46 + nameLength + extraLength + commentLength;
      if (u16(cursor + 6) > 20 || (flags & ~0x080e) ||
          (method !== 0 && method !== 8) || (method === 0 && ((flags & 6) || compressed !== expanded)) ||
          compressed === 0xffffffff || expanded === 0xffffffff || localOffset === 0xffffffff ||
          u16(cursor + 34) !== 0 || !nameLength || !has(cursor, centralLength, end) ||
          !validExtra(cursor + 46 + nameLength, extraLength)) return null;
      originalExpanded += expanded;
      // 与服务器对原 ZIP 的部件数量和解压总量限制一致，避免精简绕过原件检查。
      if (originalExpanded > 300 * 1024 * 1024) return null;

      const rawName = bytes.subarray(cursor + 46, cursor + 46 + nameLength);
      if (!(flags & 0x0800) && rawName.some(value => value >= 128)) return null;
      const name = new TextDecoder('utf-8', { fatal: true }).decode(rawName);
      if (names.has(name) || name.includes('\0') || name.startsWith('/') ||
          name.includes('\\') || name.split('/').includes('..') ||
          name.toLowerCase().endsWith('vbaproject.bin')) return null;
      names.add(name);
      const keep = /\.(?:xml|rels)$/i.test(name);

      if (!has(localOffset, 30, centralOffset) || u32(localOffset) !== 0x04034b50 ||
          u16(localOffset + 4) !== u16(cursor + 6) || u16(localOffset + 6) !== flags ||
          u16(localOffset + 8) !== method || u16(localOffset + 26) !== nameLength) return null;
      const localExtraLength = u16(localOffset + 28);
      const dataOffset = localOffset + 30 + nameLength + localExtraLength;
      if (!has(localOffset + 30, nameLength + localExtraLength, centralOffset) ||
          !equal(localOffset + 30, cursor + 46, nameLength) ||
          !validExtra(localOffset + 30 + nameLength, localExtraLength) ||
          !has(dataOffset, compressed, centralOffset)) return null;
      const crc = u32(cursor + 16);
      for (const [field, expected] of [[14, crc], [18, compressed], [22, expanded]]) {
        const actual = u32(localOffset + field);
        if (actual !== expected && (!(flags & 8) || actual !== 0)) return null;
      }
      const entry = { central: cursor, local: localOffset, nameLength, dataOffset,
        compressed, expanded, crc, flags, keep, end: dataOffset + compressed };
      entries.push(entry);
      if (keep) {
        outputSize += 30 + 46 + nameLength * 2 + compressed;
        keptCount += 1;
      }
      cursor += centralLength;
    }
    if (cursor !== end || !keptCount || keptCount === count || outputSize >= bytes.length ||
        !names.has('[Content_Types].xml') || !names.has('xl/workbook.xml') ||
        !names.has('xl/_rels/workbook.xml.rels')) return null;

    // 中央目录可乱序。逐个核对完整本地记录，拒绝重叠、隐藏部件、空隙和无效 descriptor。
    const physical = entries.slice().sort((first, second) => first.local - second.local);
    let expectedOffset = 0;
    for (let index = 0; index < physical.length; index += 1) {
      const entry = physical[index];
      const nextOffset = physical[index + 1]?.local ?? centralOffset;
      if (entry.local !== expectedOffset || entry.end > nextOffset) return null;
      if (entry.flags & 8) {
        const descriptorSize = nextOffset - entry.end;
        if (descriptorSize !== 12 && descriptorSize !== 16) return null;
        let descriptor = entry.end;
        if (descriptorSize === 16) {
          if (u32(descriptor) !== 0x08074b50) return null;
          descriptor += 4;
        }
        if (u32(descriptor) !== entry.crc || u32(descriptor + 4) !== entry.compressed ||
            u32(descriptor + 8) !== entry.expanded) return null;
      } else if (entry.end !== nextOffset) return null;
      expectedOffset = nextOffset;
    }

    const output = new Uint8Array(outputSize);
    const target = new DataView(output.buffer);
    let localPosition = 0;
    const kept = entries.filter(entry => entry.keep);
    for (const entry of kept) {
      entry.outputOffset = localPosition;
      output.set(bytes.subarray(entry.local, entry.local + 30 + entry.nameLength), localPosition);
      target.setUint16(localPosition + 6, entry.flags & ~8, true);
      target.setUint32(localPosition + 14, entry.crc, true);
      target.setUint32(localPosition + 18, entry.compressed, true);
      target.setUint32(localPosition + 22, entry.expanded, true);
      target.setUint16(localPosition + 28, 0, true);
      localPosition += 30 + entry.nameLength;
      output.set(bytes.subarray(entry.dataOffset, entry.dataOffset + entry.compressed), localPosition);
      localPosition += entry.compressed;
    }
    const outputCentralOffset = localPosition;
    for (const entry of kept) {
      output.set(bytes.subarray(entry.central, entry.central + 46 + entry.nameLength), localPosition);
      target.setUint16(localPosition + 8, entry.flags & ~8, true);
      target.setUint16(localPosition + 30, 0, true);
      target.setUint16(localPosition + 32, 0, true);
      target.setUint32(localPosition + 42, entry.outputOffset, true);
      localPosition += 46 + entry.nameLength;
    }
    target.setUint32(localPosition, 0x06054b50, true);
    target.setUint16(localPosition + 8, kept.length, true);
    target.setUint16(localPosition + 10, kept.length, true);
    target.setUint32(localPosition + 12, localPosition - outputCentralOffset, true);
    target.setUint32(localPosition + 16, outputCentralOffset, true);
    return output;
  } catch {
    return null;
  }
}
