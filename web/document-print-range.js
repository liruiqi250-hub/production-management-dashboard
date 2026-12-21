'use strict';

function parseDocumentPrintPages(value,totalPages){
 if(typeof value!=='string'||!Number.isInteger(totalPages)||totalPages<1)throw new Error('打印页码无效，请重新打开预览。');
 const text=value.trim().replace(/[，、]/g,',');
 if(!text||text.length>1000)throw new Error('请填写页码，例如 1-3,5。');
 const selected=new Set();
 for(const part of text.split(',')){
  const match=/^\s*([1-9]\d*)\s*(?:-\s*([1-9]\d*)\s*)?$/.exec(part);
  if(!match)throw new Error('页码格式不正确，请使用 1-3,5，不留空项。');
  const first=Number(match[1]),last=match[2]?Number(match[2]):first;
  if(!Number.isSafeInteger(first)||!Number.isSafeInteger(last)||last<first||last>totalPages)throw new Error('页码超出范围，请填写 1 至 '+totalPages+' 页，起始页不能大于结束页。');
  for(let page=first;page<=last;page++)selected.add(page);
 }
 const pages=[...selected].sort((a,b)=>a-b),ranges=[];
 for(let index=0;index<pages.length;index++){const first=pages[index];let last=first;while(index+1<pages.length&&pages[index+1]===last+1)last=pages[++index];ranges.push(first===last?String(first):first+'-'+last);}
 return {pages,canonical:ranges.join(','),count:pages.length};
}
