const eastern=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'})
const dateLabel=new Intl.DateTimeFormat('en-US',{timeZone:'UTC',month:'short',day:'numeric',year:'numeric'})
export function contractLabel(code,now=new Date()){
  const m=/^([A-Z0-9.-]+?)\s*(\d\d)(\d\d)(\d\d)([CP])(\d{8})$/.exec(code)
  if(!m)return code
  const expiry=Date.UTC(2000+Number(m[2]),Number(m[3])-1,Number(m[4]))
  const parts=Object.fromEntries(eastern.formatToParts(now).map(p=>[p.type,p.value]))
  const days=(expiry-Date.UTC(parts.year,parts.month-1,parts.day))/86400000
  const left=days<0?'Expired':days===0?'Expires today':days+' day'+(days===1?'':'s')+' left'
  return m[1]+' $'+Number(m[6])/1000+' '+(m[5]==='C'?'Call':'Put')+' · '+dateLabel.format(expiry)+' · '+left
}
