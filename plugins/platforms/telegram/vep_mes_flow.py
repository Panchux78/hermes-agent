"""Lista mensual de VEP en un chat privado, con el mismo informe que el panel."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
import re
import secrets
from subprocess import TimeoutExpired
from time import monotonic
from zoneinfo import ZoneInfo
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from .contabot_compartido import cargar
from .contributor_selector import CONTRIBUTOR_PROMPT, ContributorOffer, selection_command
from .fiscal_scope import InvalidCuit, validate_search_term
from .vencimientos_flow import VencimientosFlow

GRUPOS={'ganancias':'Ganancias · anticipos','bienes':'Bienes Personales','iva':'IVA','f931':'F.931'}

def botones(opciones):
    return InlineKeyboardMarkup([[InlineKeyboardButton(etiqueta,callback_data='vm:'+accion)] for etiqueta,accion in opciones])


@dataclass
class Busqueda:
    mensaje: int | None
    nonce_del_prompt: str | None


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

    async def generar_sql(self,actor,accion,**datos):
        """#346: la misma función de la base que el panel (fn_vep_generar), con el actor de Telegram."""
        def ejecutar():
            literal=VencimientosFlow._literal(json.dumps(datos,ensure_ascii=False))
            sql=f"SELECT json_build_object('r',console.fn_vep_generar_telegram({int(actor)},'{accion}',{literal}::jsonb))::text"
            return VencimientosFlow._query(sql)[0]['r']
        return await asyncio.to_thread(ejecutar)

    async def menu(self,msg,s,actor):
        self.cancelar_entrada(actor, msg)
        recientes=await self.operar(actor,'recientes')
        cfg=await self.operar(actor,'config')
        opciones=[('Elegir mes','mes'),('Consultar ARCA','buscar')]
        for reciente in recientes[:5]:
            contribuyentes = reciente.get('contribuyentes') or []
            if contribuyentes:
                identidad = contribuyentes[0]['nombre']
                if len(contribuyentes) > 1:
                    identidad += f" y {len(contribuyentes) - 1} más"
            elif reciente.get('total'):
                identidad = 'Contribuyente no disponible'
            else:
                identidad = 'Sin contribuyente registrado'
            opciones.append((f"{identidad} · {reciente['mes']} · Consulta #{reciente['id']}",
                             f"ver:{reciente['id']}:0"))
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
        informe=await asyncio.to_thread(motor.informe_generacion,datos)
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
        # #346: una fila «Del mes» con importe y sin VEP vigente se puede generar, de a una.
        # Revisión 4732, hallazgo 2: el botón lleva la clave de la obligación, no la posición en la lista.
        for f in informe['filas']:
            if f.get('generar') and any(f is visible for _, visible in entradas[pagina*6:pagina*6+6]):
                opciones.append((f"Generar VEP · {str(f.get('impuesto'))[:24]} {f.get('periodo')}",f"gen:{jid}:{f['generar']}"))
        if pagina:
            opciones.append(('Anterior',f'ver:{jid}:{pagina-1}'))
        if (pagina+1)*6<len(entradas):
            opciones.append(('Siguiente',f'ver:{jid}:{pagina+1}'))
        opciones.append(('Actualizar',f'ver:{jid}:{pagina}') if pendientes else ('Descargar Excel',f'excel:{jid}'))
        opciones.append(('Volver','start'))
        await msg.reply_text('\n\n'.join(lineas),reply_markup=botones(opciones))

    async def callback(self,query,data):
        msg=query.message; actor=query.from_user.id
        if not self.es_chat_privado(msg, actor):
            await query.answer()
            return
        clave = self.clave(actor, msg)
        accion=data[3:]
        s=self.sesiones.get(clave)
        if accion.startswith(('select:', 'cancel:')):
            parts = accion.split(':', 2)
            nonce_vigente = s and (parts[1] == s.get('selector_nonce') if parts[0] == 'select'
                                   else self._cancelacion_vigente(msg, s, accion.removeprefix('cancel:')))
            if (not s or s.get('campo') != 'buscar' or s['hasta'] < monotonic()
                    or not nonce_vigente):
                await query.answer('Esta selección ya no está vigente. Volvé a buscar.')
                return
        await query.answer()
        if not s or s['hasta']<monotonic() or accion=='start':
            s=self.sesiones[clave]={'mes':datetime.now(ZoneInfo('America/Argentina/Buenos_Aires')).strftime('%Y-%m'),
                                    'campo':None,'hasta':monotonic()+900}
        if not accion.startswith(('select:', 'cancel:')):
            self.cancelar_entrada(actor, msg)
            s['hasta']=monotonic()+900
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
            elif accion == 'buscar':
                nonce = secrets.token_hex(5)
                started = monotonic()
                s.update(campo='buscar', selector_nonce=nonce, selector_started=started, nonce_del_prompt=nonce,
                         oferta=ContributorOffer.from_rows([]))
                entrada = await msg.reply_text(
                    CONTRIBUTOR_PROMPT, reply_markup=botones([('✕  Cancelar', f'cancel:{nonce}')])
                )
                if s.get('selector_started') == started:
                    s['prompt'] = entrada.message_id
            elif accion == 'dia':
                entrada=await msg.reply_text('Día del mes (1 a 31)',reply_markup=ForceReply(selective=True))
                s.update(campo='dia',prompt=entrada.message_id)
            elif accion.startswith('select:'):
                choice = re.fullmatch(r'select:([0-9a-f]{10}):([0-9]+)', accion)
                if (choice and self.sesiones.get(clave) is s and s.get('campo') == 'buscar'
                        and not s.get('cancelacion_pendiente')
                        and choice[1] == s.get('selector_nonce') and s['oferta'].pick(int(choice[2]))):
                    await self._iniciar_cliente(msg, actor, s, int(choice[2]))
            elif accion.startswith('cancel:'):
                if (self.sesiones.get(clave) is s and s.get('campo') == 'buscar'
                        and self._cancelacion_vigente(msg, s, accion.removeprefix('cancel:'))):
                    await self.menu(msg, s, actor)
            elif re.fullmatch(r'ver:\d+:\d+',accion):
                _,jid,pagina=accion.split(':')
                await self.resultado(msg,actor,int(jid),int(pagina))
            elif re.fullmatch(r'gen:\d+:[0-9]{1,4}\|[0-9]{1,4}\|[0-9]{1,4}\|[0-9]{4}(-[0-9]{2})?\|[0-9]{1,4}',accion):
                _,jid,obligacion=accion.split(':',2)
                await self.generar(msg,actor,int(jid),obligacion)
            elif re.fullmatch(r'gver:\d+',accion):
                await self.generacion(msg,actor,int(accion[5:]))
            elif re.fullmatch(r'gent:\d+:[0-2]',accion):
                _,gid,n=accion.split(':')
                await self.generacion(msg,actor,int(gid),int(n))
            elif re.fullmatch(r'gok:\d+:[0-2]:[0-9a-f]{16}',accion):
                _,gid,n,prefijo=accion.split(':')
                await self.confirmar_generacion(msg,actor,int(gid),int(n),prefijo)
            elif re.fullmatch(r'grel:\d+',accion):
                await self.releer(msg,actor,int(accion[5:]))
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

    async def generar(self,msg,actor,jid,obligacion):
        """Vista previa de una obligación: abre la consulta nueva o retoma la generación vigente de esa obligación.
        Un incierto se devuelve tal cual: lo resuelve sólo su relectura propia (revisión 4732, hallazgo 4)."""
        motor=cargar('contabot_vep_mes')
        datos=await self.operar(actor,'leer',id=jid)
        fila=await asyncio.to_thread(motor.buscar_obligacion,datos,obligacion)
        if fila is None or not motor.generable(fila,datos):
            motivo=fila['motivo'] if fila else 'La obligación no figura en una sola fila de esta consulta.'
            await msg.reply_text(f'Esta fila no se puede generar: {motivo}',reply_markup=botones([('Volver',f'ver:{jid}:0')]))
            return
        creado=await self.generar_sql(actor,'preparar',**motor.pedido_generacion(fila,jid))
        if creado is None:
            raise ValueError('fuera_del_estudio')
        await self.generacion(msg,actor,creado['id'])

    async def _vista(self,actor,gid):
        g=await self.generar_sql(actor,'leer',id=gid)
        if g is None:
            raise ValueError('fuera_del_estudio')
        return g,await asyncio.to_thread(cargar('contabot_vep_mes').vista_generacion,g)

    async def generacion(self,msg,actor,gid,n=None):
        """La tarjeta. La entidad elegida viaja en el botón (no en la sesión) y «Confirmar» lleva el comienzo de la
        huella de esta oferta: tocar el botón de una tarjeta vieja no confirma la nueva (revisión 4732, hallazgo 3)."""
        motor=cargar('contabot_vep_mes')
        _,v=await self._vista(actor,gid)
        entidades=v['entidades']
        entidad=entidades[n] if n is not None else (v['entidad'] or v['entidad_sugerida'])
        lineas=[f"Generar VEP · Consulta #{v['lista']}" if v['lista'] else 'Generar VEP',v['mensaje']]
        t=v['tarjeta']
        if t:
            vence=datetime.strptime(t['vencimiento'],'%Y-%m-%d').strftime('%d/%m/%Y')
            lineas.append('\n'.join([f"Cliente: {t['cliente']}",f"Impuesto: {t['impuesto']} ({t['impuesto_codigo']})",
                f"Concepto: {t['concepto']} ({t['concepto_codigo']}) · Subconcepto {t['subconcepto']}",
                f"Período: {t['periodo']} · Anticipo/Cuota: {t['cuota']}",
                f"Importe: $ {motor.importe_argentino(Decimal(t['importe']))}",f"Vencimiento: {vence}"]))
            for c in v['cambios']:
                lineas.append(f"Cambió {c['campo']}: {c['antes']} → {c['despues']}")
        if v['numero']:
            lineas.append(f"VEP {v['numero']}")
        if v['captcha']:
            lineas.append('ARCA te manda la imagen del CAPTCHA en este chat: respondela ahí y después tocá «Actualizar».')
        opciones=[]
        if v['etapa']=='lista':
            lineas.append('Entidad de pago: '+(entidad or 'elegí una'))
            if v.get('vence'):
                lineas.append(f"Esta vista previa vale hasta las {v['vence'][11:16]}.")
            if not v['habilitada']:
                lineas.append(motor.NO_HABILITADA)
            opciones.extend((('✓ ' if e==entidad else '')+e,f'gent:{gid}:{i}') for i,e in enumerate(entidades))
            if entidad in entidades:
                opciones.append(('Confirmar y generar VEP',f"gok:{gid}:{entidades.index(entidad)}:{v['ofertas'][entidad][:16]}"))
        elif v['etapa']=='incierto':
            if (v['relectura'] or {}).get('etapa') in ('consultando','captcha'):
                opciones.append(('Actualizar',f'gver:{gid}'))
            opciones.append(('Volver a consultar SETI',f'grel:{gid}'))
        elif v['etapa'] in ('consultando','captcha','pendiente','generando'):
            opciones.append(('Actualizar',f'gver:{gid}'))
        opciones.append(('Volver','start'))
        await msg.reply_text('\n\n'.join(lineas),reply_markup=botones(opciones))

    async def confirmar_generacion(self,msg,actor,gid,n,prefijo):
        """Confirma sólo si la oferta vigente de esa entidad es la de la tarjeta tocada."""
        _,v=await self._vista(actor,gid)
        if v['etapa'] in ('pendiente','generando','incierto','confirmado','no_habilitada','cancelada'):
            await self.generacion(msg,actor,gid)
            return
        entidad=v['entidades'][n]
        huella=(v['ofertas'] or {}).get(entidad) if v['etapa']=='lista' else None
        if not huella or not huella.startswith(prefijo):
            await msg.reply_text('Los datos o la entidad cambiaron desde esta tarjeta. Revisá la tarjeta nueva y confirmá ahí.')
            await self.generacion(msg,actor,gid,n)
            return
        t=v['tarjeta']
        await self.generar_sql(actor,'confirmar',id=gid,huella=huella,entidad=entidad,importe=t['importe'],
                               vencimiento=t['vencimiento'],previos=v.get('previos') or [])
        await self.generacion(msg,actor,gid,n)

    async def releer(self,msg,actor,gid):
        """Conciliación de un incierto (la misma regla que el panel): resuelve con la relectura propia terminada,
        espera la que está en curso o pide otra."""
        motor=cargar('contabot_vep_mes')
        g,v=await self._vista(actor,gid)
        if v['etapa']!='incierto':
            await self.generacion(msg,actor,gid)
            return
        etapa=(v['relectura'] or {}).get('etapa')
        if etapa=='resuelta':
            await self.generar_sql(actor,'resolver',id=gid,lista=g['relectura_lista'],**motor.conciliar(g))
        elif etapa not in ('consultando','captcha'):
            if await self.generar_sql(actor,'releer',id=gid) is None:
                await msg.reply_text('El intento puede seguir en curso en ARCA. Volvé a consultar en unos minutos.')
        await self.generacion(msg,actor,gid)

    @staticmethod
    def clave(actor, msg=None):
        tema = getattr(msg, 'message_thread_id', None) if getattr(msg, 'is_topic_message', False) is True else None
        return actor if tema is None else (actor, str(tema))

    @staticmethod
    def es_chat_privado(msg, actor):
        chat = getattr(msg, 'chat', None)
        return getattr(chat, 'type', None) == 'private' and chat.id == actor

    @staticmethod
    def _cancelacion_vigente(msg, estado, nonce):
        if nonce and nonce == estado.get('selector_nonce'):
            return True
        busqueda = estado.get('busqueda')
        return bool(busqueda and nonce and nonce == busqueda.nonce_del_prompt
                    and getattr(msg, 'message_id', None) == estado.get('prompt'))

    def marcar_cancelacion(self, msg, actor, nonce=None) -> bool:
        """Devuelve si esta entrada válida reitera una cancelación ya pendiente."""
        if not self.es_chat_privado(msg, actor):
            return False
        estado = self.sesiones.get(self.clave(actor, msg))
        if not estado or estado.get('campo') != 'buscar' or estado['hasta'] < monotonic():
            return False
        if nonce is not None:
            if not self._cancelacion_vigente(msg, estado, nonce):
                return False
        elif self.entrada_pendiente(msg) is not estado or selection_command(msg.text) != 'cancelar':
            return False
        else:
            busqueda = estado.get('busqueda')
            anterior = busqueda.mensaje if busqueda is not None else estado.get('prompt')
            if anterior is not None and msg.message_id <= anterior:
                return False
        reiterada = 'busqueda' in estado and estado.get('cancelacion_pendiente', False)
        estado['cancelacion_pendiente'] = True
        return reiterada

    def cancelar_entrada(self, actor, msg=None):
        if s := self.sesiones.get(self.clave(actor, msg)):
            for key in ('campo', 'prompt', 'selector_nonce', 'selector_started', 'oferta',
                        'busqueda', 'nonce_del_prompt', 'cancelacion_pendiente'):
                s.pop(key, None)

    async def _iniciar_cliente(self, msg, actor, state, cid):
        self.cancelar_entrada(actor, msg)
        r = await self.operar(actor, 'iniciar', mes=state['mes'], cliente=cid)
        await self.resultado(msg, actor, r['id'], 0)

    async def _buscar(self, msg, actor, state):
        term = selection_command(msg.text)
        if term == 'cancelar':
            await self.menu(msg, state, actor)
            return
        if state.get('cancelacion_pendiente'):
            return
        if not term or term == 'listo':
            await msg.reply_text(CONTRIBUTOR_PROMPT)
            return
        nonce = secrets.token_hex(5)
        busqueda = Busqueda(getattr(msg, 'message_id', None), state.pop('nonce_del_prompt', None))
        state.update(selector_nonce=nonce, oferta=ContributorOffer.from_rows([]), busqueda=busqueda)
        error = None
        try:
            try:
                query = validate_search_term(msg.text)[:100]
                rows = await self._clientes(actor, query)
            except InvalidCuit:
                error = 'El CUIT no es válido. Revisalo y escribilo de nuevo.'
            except (RuntimeError, TimeoutExpired, ValueError):
                error = 'No se pudo leer la cartera. Probá nuevamente.'
            if (self.sesiones.get(self.clave(actor, msg)) is not state or state.get('busqueda') is not busqueda
                    or state.get('cancelacion_pendiente') or state['hasta'] < monotonic()):
                return
            # From here on, the prompt's Cancel belongs to a replaced offer.
            busqueda.nonce_del_prompt = None
            if error:
                await msg.reply_text(error, reply_markup=botones([('✕  Cancelar', f'cancel:{nonce}')]))
                return
            offer = ContributorOffer.from_rows(rows)
            state['oferta'] = offer
            if offer.single is not None:
                await self._iniciar_cliente(msg, actor, state, int(offer.single['id']))
            else:
                await msg.reply_text(offer.message, reply_markup=offer.keyboard(
                    callback_prefix='vm', nonce=nonce, cancel_text='✕  Cancelar'))
        finally:
            # Keep the latch and original button valid until its ordered handler acknowledges it.
            if state.get('busqueda') is busqueda and not state.get('cancelacion_pendiente'):
                state.pop('busqueda')

    async def _clientes(self, actor, query):
        sql = ("SELECT row_to_json(c)::text FROM console.fn_vep_mes_buscar_telegram("
               f"{int(actor)},{VencimientosFlow._literal(query)}) c;")
        return await asyncio.to_thread(VencimientosFlow._query, sql)

    def entrada_pendiente(self, msg):
        actor = msg.from_user.id if msg.from_user else None
        state = self.sesiones.get(self.clave(actor, msg))
        if not state or not state.get('campo') or not self.es_chat_privado(msg, actor):
            return None
        if msg.reply_to_message is not None:
            return state if msg.reply_to_message.message_id == state.get('prompt') else None
        value = (msg.text or '').strip()
        return state if state['campo'] == 'buscar' and value and not value.startswith('/') else None

    async def text(self, msg, *, solo_preferencia=False):
        state = self.entrada_pendiente(msg)
        if state is None or state['hasta'] < monotonic():
            return False
        actor = msg.from_user.id
        if state['campo'] == 'buscar':
            if solo_preferencia:
                return False
            try:
                await self._buscar(msg, actor, state)
            except (RuntimeError, ValueError, KeyError):
                await msg.reply_text('No se pudo completar la consulta para tu estudio.',
                                     reply_markup=botones([('Volver', 'start')]))
            return True
        value = (msg.text or '').strip()
        self.cancelar_entrada(actor, msg)
        if re.fullmatch(r'\d{1,2}', value) and 1 <= int(value) <= 31 and 'config' in state:
            state['config']['dia'] = int(value)
            await self.config(msg, state)
        else:
            await msg.reply_text('El valor ingresado no es válido.', reply_markup=botones([('Volver', 'start')]))
        return True
