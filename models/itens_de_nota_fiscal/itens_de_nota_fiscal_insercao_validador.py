from models.base_validador import BaseValidatorIns
from models.registry import RegistryValidators
import datetime
from models.common import CONFIGURACOES_MODULOS
import pandas as pd
from utils.sigma_cache import SigmaIndisponivel, carregar_indice

class ItensNotaFiscalValidator(BaseValidatorIns):
    def __init__(self, df):
        super().__init__(df)
        self.config = CONFIGURACOES_MODULOS['modulo_itens_nota_fiscal']
        self.cabecalho_str = self.config['cabecalho_str']
        self.cabecalho = self.trata_cabecalho(self.cabecalho_str)
        self.datas_abreviadas = self.config['datas_abreviadas']
        self.datas_completas = self.config['datas_completas']
        self.campos_obrigatorios = self.config['campos_obrigatorios']
        self.campos_monetarios = self.config['campos_monetarios']
        self.limites_tamanho = self.config['limites_tamanho']
        self.campo_contrato = []

        self.campos_cnpj = ['CNPJ_FORN']
        self.campos_inteiros = ['NUM_OS', 'COD_MAT_SERV']

    def _validar_unidade_de_medida(self, unidade_esperada, codigo, idx):
        """Compara a unidade informada com a unidade da base Sigma."""
        unidade_informada = str(self.df.at[idx, 'UNID_MED']).strip() if pd.notna(
            self.df.at[idx, 'UNID_MED']) else None
        if unidade_informada != unidade_esperada:
            self._registrar_erro(
                idx,
                f"UNID_MED: Unidade de medida inválida para o código {codigo}. "
                f"Esperado: {unidade_esperada}"
            )

    def _indice_sigma(self, base, indices):
        if base in indices:
            return indices[base]
        try:
            indices[base] = carregar_indice(base)
        except SigmaIndisponivel:
            indices[base] = None
        return indices[base]

    def validar_campos_cod(self):
        if 'MAT_OU_SERV' not in self.df.columns or 'COD_MAT_SERV' not in self.df.columns:
            return

        indices = {}
        for idx, row in self.df.iterrows():
            valor = row['MAT_OU_SERV']
            codigo = str(row['COD_MAT_SERV']).strip() if pd.notna(row['COD_MAT_SERV']) else None

            if valor and valor not in ['M', 'S']:
                self._registrar_erro(idx, "MAT_OU_SERV: Campo inválido. Deve ser 'M' ou 'S'.")
                continue

            if pd.isna(valor):
                continue

            tipo = str(valor).strip().upper()
            if tipo == 'M':
                base = 'materiais'
                rotulo = 'materiais'
                chave = codigo
            elif tipo == 'S':
                base = 'servicos'
                rotulo = 'serviços'
                chave = codigo.upper() if codigo else None
            else:
                continue

            indice = self._indice_sigma(base, indices)
            if indice is None:
                self._registrar_erro(
                    idx,
                    f"COD_MAT_SERV: Não foi possível consultar a base sigma de {rotulo}."
                )
                continue
            if not chave:
                continue
            if chave not in indice:
                self._registrar_erro(
                    idx,
                    f"COD_MAT_SERV: Código {codigo} não encontrado na base sigma de {rotulo}."
                )
                continue
            self._validar_unidade_de_medida(indice[chave], codigo, idx)

    def validar_especifico(self):
        self.validar_inteiros()
        self.validar_datas()
        self.validar_tamanho_campos()
        self.validar_valores_monetarios()
        self.validar_documentos_pdf()
        self.validar_cnpj()
#        self.validar_campos_cod()

RegistryValidators.register_ins('modulo_itens_nota_fiscal', ItensNotaFiscalValidator)