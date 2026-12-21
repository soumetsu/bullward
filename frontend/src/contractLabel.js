const eastern=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'})
const dateLabel=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',month:'short',day:'numeric',year:'numeric'})
export function contractParts(code,now=new Date()){
  const m=/^([A-Z0-9.-]+?)\s*(\d\d)(\d\d)(\d\d)([CP])(\d{8})$/.exec(code)
  if(!m)return null
  const expiry=Date.UTC(2000+Number(m[2]),Number(m[3])-1,Number(m[4]))
  const parts=Object.fromEntries(eastern.formatToParts(now).map(p=>[p.type,p.value]))
  const days=(expiry-Date.UTC(parts.year,parts.month-1,parts.day))/86400000
  const date = m[3] + '/' + m[4] + (parts.year === '20' + m[2] ? '' : '/20' + m[2])
  return { symbol: m[1], date, expiry, days, strike: Number(m[6])/1000, type: m[5]==='C'?'Call':'Put' }
}

export function contractLabel(code,now=new Date()){
  const contract = contractParts(code, now)
  if (!contract) return code
  const { symbol, expiry, days, strike, type } = contract
  const left=days<0?'Expired':days===0?'Expires today':days+' day'+(days===1?'':'s')+' left'
  return symbol+' $'+strike+' '+type+' · '+dateLabel.format(expiry)+' · '+left
}
