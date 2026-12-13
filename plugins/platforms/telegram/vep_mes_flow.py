"""Lista mensual de VEP en un chat privado, con el mismo informe que el panel."""
from __future__ import annotations
import asyncio
from datetime import datetime
from decimal import Decimal
import json
import re
from time import monotonic
from zoneinfo import ZoneInfo
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from .contabot_compartido import cargar
from .vencimientos_flow import VencimientosFlow

GRUPOS={'ganancias':'Ganancias · anticipos','bienes':'Bienes Personales','iva':'IVA','f931':'F.931'}

def botones(opciones):
    return InlineKeyboardMarkup([[InlineKeyboardButton(etiqueta,callback_data='vm:'+accion)] for etiqueta,accion in opciones])

class VepMesFlow:
    def __init__(self):
        self.sesiones={}

    async def operar(self,actor,accion,**datos):
        def ejecutar():
            literal=VencimientosFlow._literal(json.dumps(datos,ensure_ascii=False))
            sql=f"SELECT json_build_object('r',console.fn_vep_mes_telegram({int(actor)},'{accion}',{literal}::jsonb))::text"
            return VencimientosFlow._query(sql)[0]['r']
        resultado=await asyncio.to_thread(ejecutar)
        if resultado is None:
            raise ValueError('fuera_del_estudio')
        return resultado

    async def menu(self,msg,s,actor):
        s['campo']=None
        recientes=await self.operar(actor,'recientes')
        cfg=await self.operar(actor,'config')
        opciones=[('Elegir mes','mes'),('Consultar ARCA','buscar')]
        opciones.extend((f"{r['mes']} · Consulta #{r['id']}",f"ver:{r['id']}:0") for r in recientes[:5])
        if cfg['editable']:
            opciones.append(('Preferencias del estudio','config'))
        await msg.reply_text(f"VEP del mes · {s['mes']}",reply_markup=botones(opciones))

    async def config(self,msg,s):
        cfg=s['config']
        opciones=[(('✓ ' if g in cfg['impuestos'] else '')+v,'grupo:'+g) for g,v in GRUPOS.items()]
        opciones.extend([(f"Día del mes: {cfg['dia']}",'dia'),('Guardar preferencias','guardar'),('Volver','start')])
        await msg.reply_text('Preferencias del estudio. La generación automática está desactivada.',reply_markup=botones(opciones))

    async def resultado(self,msg,actor,jid,pagina,descargar=False):
        datos=await self.operar(actor,'leer',id=jid)
        motor=cargar('contabot_vep_mes')
        informe=await asyncio.to_thread(motor.informe,datos)
        pendientes=informe['pendientes']
        if descargar and not pendientes:
            libro=await asyncio.to_thread(motor.excel,informe)
            await msg.reply_document(document=libro,filename=f"VEP-{informe['mes']}.xlsx")
            return
        entradas = [(f['seccion'], f) for f in informe['filas']]
        entradas.extend(('F.931 informativo', f) for f in informe.get('informativas', []))
        entradas.extend(('Aviso', a) for a in informe.get('avisos', []))
        pagina=max(0,min(pagina,(len(entradas)-1)//6))
        lineas=[f"VEP del mes · {informe['mes']} · Consulta #{jid}"]
        if pendientes:
            lineas.append(f'Consultas pendientes en ARCA: {pendientes}')
        for seccion, f in entradas[pagina*6:pagina*6+6]:
            valor = f.get('importe')
            imp = f'$ {motor.importe_argentino(Decimal(valor))}' if valor is not None else ''
            numero = f.get('numero')
            datos = (f['cliente'], f.get('impuesto'), f.get('periodo'), f.get('concepto'), f.get('cuota'),
                     imp, f.get('fecha'), f'VEP {numero}' if numero else '',
                     f.get('estado'), f['motivo'])
            lineas.append(seccion + ' · ' + ' · '.join(str(x)[:100] for x in datos if x)[:530])
        opciones=[]
        if pagina:
            opciones.append(('Anterior',f'ver:{jid}:{pagina-1}'))
        if (pagina+1)*6<len(entradas):
            opciones.append(('Siguiente',f'ver:{jid}:{pagina+1}'))
        opciones.append(('Actualizar',f'ver:{jid}:{pagina}') if pendientes else ('Descargar Excel',f'excel:{jid}'))
        opciones.append(('Volver','start'))
        await msg.reply_text('\n\n'.join(lineas),reply_markup=botones(opciones))

    async def callback(self,query,data):
        msg=query.message; actor=query.from_user.id
        await query.answer()
        if msg.chat.type!='private' or msg.chat.id!=actor:
            return
        accion=data[3:]
        s=self.sesiones.get(actor)
        if not s or s['hasta']<monotonic() or accion=='start':
            s=self.sesiones[actor]={'mes':datetime.now(ZoneInfo('America/Argentina/Buenos_Aires')).strftime('%Y-%m'),
                                    'campo':None,'hasta':monotonic()+900}
        s['hasta']=monotonic()+900
        self.cancelar_entrada(actor)
        try:
            if accion=='start':
                await self.menu(msg,s,actor)
            elif accion=='mes' or accion.startswith('mes:'):
                meses=await self.operar(actor,'meses')
                if accion[4:] in meses:
                    s['mes']=accion[4:]
                    await self.menu(msg,s,actor)
                else:
                    await msg.reply_text('Elegí el mes de la agenda.',reply_markup=botones([(m,'mes:'+m) for m in meses]))
            elif accion in ('buscar','dia'):
                prompt={'buscar':'Nombre del cliente','dia':'Día del mes (1 a 31)'}[accion]
                entrada=await msg.reply_text(prompt,reply_markup=ForceReply(selective=True))
                s.update(campo=accion,prompt=entrada.message_id)
            elif re.fullmatch(r'cliente:[1-9][0-9]*', accion):
                cid = int(accion.split(':')[1])
                r=await self.operar(actor,'iniciar',mes=s['mes'],cliente=cid)
                await self.resultado(msg,actor,r['id'],0)
            elif re.fullmatch(r'ver:\d+:\d+',accion):
                _,jid,pagina=accion.split(':')
                await self.resultado(msg,actor,int(jid),int(pagina))
            elif re.fullmatch(r'excel:\d+',accion):
                await self.resultado(msg,actor,int(accion.split(':')[1]),0,True)
            elif accion=='config':
                s['config']=await self.operar(actor,'config')
                if s['config']['editable']:
                    await self.config(msg,s)
            elif accion.startswith('grupo:') and accion[6:] in GRUPOS and 'config' in s:
                g=accion[6:]; grupos=s['config']['impuestos']
                if g in grupos:
                    grupos.remove(g)
                else:
                    grupos.append(g)
                await self.config(msg,s)
            elif accion=='guardar' and 'config' in s:
                cfg=s['config']
                await self.operar(actor,'guardar',dia=cfg['dia'],impuestos=cfg['impuestos'])
                await msg.reply_text('Preferencias guardadas.')
                await self.menu(msg,s,actor)
            else:
                await self.menu(msg,s,actor)
        except (RuntimeError,ValueError,KeyError):
            await msg.reply_text('No se pudo completar la consulta para tu estudio.',reply_markup=botones([('Volver','start')]))

    def cancelar_entrada(self, actor):
        if s := self.sesiones.get(actor):
            s.pop('campo', None)
            s.pop('prompt', None)

    async def text(self,msg):
        actor=msg.from_user.id if msg.from_user else None
        s=self.sesiones.get(actor)
        if not s or not s.get('campo') or s['hasta']<monotonic() or msg.chat.type!='private' or msg.chat.id!=actor:
            return False
        valor=(msg.text or '').strip()
        campo=s['campo']
        if msg.reply_to_message is not None:
            if msg.reply_to_message.message_id!=s.get('prompt'):
                return False
        elif campo!='buscar' or not valor or valor.startswith('/'):
            return False
        self.cancelar_entrada(actor)
        try:
            if campo=='dia' and re.fullmatch(r'\d{1,2}',valor) and 1<=int(valor)<=31 and 'config' in s:
                s['config']['dia']=int(valor)
                await self.config(msg,s)
            elif campo=='buscar' and valor:
                rows=await self.operar(actor,'clientes',q=valor[:100])
                opciones=[(r['nombre'][:60],f"cliente:{r['cid']}") for r in rows]
                await msg.reply_text('Elegí un cliente.' if opciones else 'Sin coincidencias.',reply_markup=botones(opciones+[('Volver','start')]))
            else:
                await msg.reply_text('El valor ingresado no es válido.',reply_markup=botones([('Volver','start')]))
        except (RuntimeError,ValueError):
            await msg.reply_text('No se pudo leer la cartera.',reply_markup=botones([('Volver','start')]))
        return True
