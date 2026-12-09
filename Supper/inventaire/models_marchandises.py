# inventaire/models_marchandises.py
# ===================================================================
# MODÈLES - FICHE D'INVENTAIRE DU TRAFIC DES TRANSPORTEURS DE BIENS ET MARCHANDISES
# Fiche papier DGI / PSRR : une fiche = un poste de péage + une date ; chaque ligne = un véhicule
# (immatriculation, type, chargé/à vide, chargement visible, sens « allant vers »).
# Différence avec les transporteurs de PERSONNES : pas d'agence ; le regroupement se fait par
# TYPE DE VÉHICULE (et, en option, par contenu transporté).
#
# Deux modèles :
#   1. InventaireMarchandises      : l'en-tête (poste + date) = la « fiche »
#   2. DetailVehiculeMarchandises  : une ligne = un véhicule passé au poste
# ===================================================================

import datetime                                      # jour de la semaine

from django.conf import settings                     # modèle utilisateur
from django.db import models                         # classes de base des modèles
from django.utils import timezone                    # date/heure avec fuseau
from django.utils.translation import gettext_lazy as _   # textes traduisibles FR/EN

from inventaire.models_transporteurs import afficher_plaque, normaliser_plaque   # mêmes règles de plaque que les personnes

__all__ = ['TypeVehiculeMarchandise', 'EtatChargement', 'Chargement', 'InventaireMarchandises',
           'DetailVehiculeMarchandises', 'JOURS_SEMAINE']

JOURS_SEMAINE = ['Lundi', 'Mardi', 'Mercredi', 'Jeudi', 'Vendredi', 'Samedi', 'Dimanche']   # affichage FR


class TypeVehiculeMarchandise(models.TextChoices):
    """Les 4 cases « TYPE DE VÉHICULE » de la fiche papier."""
    CARGO = 'cargo', _('Cargo')                                          # camion cargo
    SEMI_REMORQUE = 'semi_remorque', _('Semi-remorque / Remorque')       # semi-remorque ou remorque
    CITERNE = 'citerne', _('Citerne')                                    # citerne
    BENNE = 'benne', _('Benne')                                          # benne


class EtatChargement(models.TextChoices):
    """Colonne « Chargé (C) ou A vide (V) »."""
    CHARGE = 'C', _('Chargé')
    VIDE = 'V', _('À vide')


class Chargement(models.TextChoices):
    """Colonne « Chargement visible » : codes de la fiche."""
    GR = 'GR', _('Grumes / Bois ronds')
    CM = 'CM', _('Ciment')
    SB = 'SB', _('Sable / Gravier / Pouzzolane')
    CT = 'CT', _('Carburant')
    BT = 'BT', _('Bétail')
    CR = 'CR', _('Céréales / Vivres')
    MD = 'MD', _('Marchandises diverses / bâché')
    NV = 'NV', _('Chargement non visible')   # véhicule chargé mais contenu invisible (camion bâché/fermé)


class InventaireMarchandises(models.Model):
    """Une fiche d'inventaire du trafic de marchandises pour un poste et un jour."""

    poste = models.ForeignKey('accounts.Poste', on_delete=models.CASCADE,
                              related_name='inventaires_marchandises', verbose_name=_("Poste"))
    date = models.DateField(verbose_name=_("Date"))                      # jour concerné
    numero_fiche = models.CharField(max_length=40, blank=True, default='', verbose_name=_("Fiche N°"))   # numéro papier
    nom_compteur = models.CharField(max_length=150, blank=True, default='', verbose_name=_("Nom du compteur"))
    agent_saisie = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
                                     related_name='inventaires_marchandises_saisis', verbose_name=_("Saisi par"))
    date_saisie = models.DateTimeField(default=timezone.now, verbose_name=_("Validé le"))
    derniere_modification_par = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                                  related_name='inventaires_marchandises_modifies')
    date_derniere_modification = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Inventaire du trafic de marchandises")
        verbose_name_plural = _("Inventaires du trafic de marchandises")
        unique_together = [('poste', 'date')]                            # une seule fiche par poste et par jour
        ordering = ['-date', 'poste__nom']
        indexes = [models.Index(fields=['date']), models.Index(fields=['poste', 'date'])]

    def __str__(self):
        return f"{self.poste} - {self.date:%d/%m/%Y}"

    @property
    def jour_semaine(self):
        """Jour de la semaine en français (ligne « Jour de la semaine » de la fiche)."""
        return JOURS_SEMAINE[self.date.weekday()]

    @property
    def total_vehicules(self):
        return self.vehicules.count()


class DetailVehiculeMarchandises(models.Model):
    """Un véhicule de marchandises passé au poste."""

    inventaire = models.ForeignKey(InventaireMarchandises, on_delete=models.CASCADE,
                                   related_name='vehicules', verbose_name=_("Fiche"))
    numero = models.PositiveIntegerField(default=0, verbose_name=_("N°"))   # ordre sur la fiche papier
    plaque = models.CharField(max_length=30, verbose_name=_("Immatriculation"))
    plaque_normalisee = models.CharField(max_length=30, db_index=True, editable=False)   # recherche / rapprochement
    type_vehicule = models.CharField(max_length=20, choices=TypeVehiculeMarchandise.choices, verbose_name=_("Type de véhicule"))
    etat = models.CharField(max_length=1, choices=EtatChargement.choices, verbose_name=_("Chargé / à vide"))
    chargement = models.CharField(max_length=2, choices=Chargement.choices, blank=True, default='',
                                  verbose_name=_("Chargement visible"))   # vide si le véhicule est à vide
    sens = models.CharField(max_length=120, blank=True, default='', verbose_name=_("Sens allant vers"))

    class Meta:
        verbose_name = _("Véhicule de marchandises")
        verbose_name_plural = _("Véhicules de marchandises")
        ordering = ['inventaire_id', 'numero', 'id']
        indexes = [models.Index(fields=['plaque_normalisee', 'inventaire']),
                   models.Index(fields=['type_vehicule', 'chargement'])]

    def __str__(self):
        return f"{self.plaque} ({self.get_type_vehicule_display()})"

    def save(self, *args, **kwargs):
        self.plaque = afficher_plaque(self.plaque)                       # plaque propre
        self.plaque_normalisee = normaliser_plaque(self.plaque)          # version de recherche
        if self.etat == EtatChargement.VIDE:                             # à vide : pas de chargement
            self.chargement = ''
        super().save(*args, **kwargs)
