# inventaire/services/nettoyage_media.py
# ===================================================================
# NETTOYAGE DE L'ESPACE DISQUE (dossier media)
#  1) Fichiers temporaires abandonnés (téléversements jamais confirmés).
#  2) Compression des photos volumineuses (quittances, historiques...), SUR PLACE :
#     le nom et le chemin du fichier ne changent pas, la base de données n'est donc pas touchée.
#  3) Fichiers orphelins (présents sur le disque mais liés à aucun enregistrement).
#  4) Compression automatique des nouvelles photos dès le téléversement.
# Aucune suppression de données métier référencées en base.
# ===================================================================

import io                                                   # tampon mémoire pour la compression
import json                                                 # fichier d'état (fichiers déjà compressés)
import logging                                              # journal technique
import os                                                   # parcours et suppression de fichiers
import time                                                 # âge des fichiers et budget de temps

from django.apps import apps                                # liste des modèles (champs fichier)
from django.conf import settings                            # MEDIA_ROOT
from django.core.files.base import ContentFile              # fichier en mémoire (compression à l'upload)
from django.db import models                                # FileField / ImageField

logger = logging.getLogger(__name__)                        # logger du module

# --- Paramètres de compression ---
SEUIL_COMPRESSION = 1_200_000        # on ne touche qu'aux images de plus de 1,2 Mo
COTE_MAX = 2000                      # plus grand côté après compression (px) : quittance toujours lisible
QUALITE_JPEG = 80                    # qualité JPEG (bon compromis taille / lisibilité)
GAIN_MINI = 0.10                     # on garde la version compressée seulement si elle gagne au moins 10 %
EXTENSIONS_IMAGES = ('.jpg', '.jpeg', '.png')               # formats compressés sur place

# --- Dossiers concernés ---
DOSSIERS_TEMP = ['temp_quittances', 'temp_quittances_pesage', 'temp_uploads', 'temp']   # téléversements en attente
DOSSIERS_COMPRESSION = ['quittances', 'quittances_pesage', 'historiques_quittances',
                        'historiques_pesage', 'abonnements']          # les dossiers temp_* sont supprimés, pas compressés
DOSSIERS_ORPHELINS = ['quittances', 'quittances_pesage', 'historiques_quittances', 'abonnements']
AGE_MINI_ORPHELIN_JOURS = 7                                 # un orphelin récent n'est jamais supprimé

FICHIER_ETAT = '.compression_faite.json'                    # {chemin relatif: taille après compression}


def _racine():
    """Chemin absolu du dossier media."""
    return str(settings.MEDIA_ROOT)


def _parcourir(dossier_relatif):
    """Génère (chemin_absolu, chemin_relatif, taille, mtime) pour chaque fichier d'un sous-dossier de media."""
    base = os.path.join(_racine(), dossier_relatif)
    for racine, _dirs, fichiers in os.walk(base):
        for nom in fichiers:
            chemin = os.path.join(racine, nom)
            try:
                st = os.stat(chemin)
            except OSError:
                continue                                    # fichier disparu entre-temps
            yield chemin, os.path.relpath(chemin, _racine()).replace(os.sep, '/'), st.st_size, st.st_mtime


def _lire_etat():
    """Lit le fichier d'état des compressions déjà faites."""
    try:
        with open(os.path.join(_racine(), FICHIER_ETAT), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _ecrire_etat(etat):
    """Écrit le fichier d'état."""
    try:
        with open(os.path.join(_racine(), FICHIER_ETAT), 'w', encoding='utf-8') as f:
            json.dump(etat, f)
    except OSError as e:
        logger.warning("Impossible d'écrire l'état de compression : %s", e)


def formater_taille(octets):
    """12345678 -> « 11,8 Mo »."""
    for unite in ('o', 'Ko', 'Mo', 'Go'):
        if octets < 1024 or unite == 'Go':
            return (f"{octets:.0f} {unite}" if unite == 'o' else f"{octets:.1f} {unite}".replace('.', ','))
        octets /= 1024


# ===================================================================
# COMPRESSION D'UNE IMAGE
# ===================================================================
def _compresser_octets(donnees, extension):
    """
    Compresse des octets d'image. Retourne les nouveaux octets (même format) ou None si impossible.
    Applique l'orientation EXIF, réduit à COTE_MAX px, recompresse.
    """
    from PIL import Image, ImageOps                          # Pillow (déjà installé pour les QR codes)
    try:
        img = Image.open(io.BytesIO(donnees))
        img = ImageOps.exif_transpose(img)                   # photo droite comme à l'écran
        if max(img.size) > COTE_MAX:
            img.thumbnail((COTE_MAX, COTE_MAX), Image.LANCZOS)   # réduction proportionnelle
        sortie = io.BytesIO()
        if extension in ('.jpg', '.jpeg'):
            if img.mode not in ('RGB', 'L'):
                img = img.convert('RGB')                     # JPEG ne gère pas la transparence
            img.save(sortie, 'JPEG', quality=QUALITE_JPEG, optimize=True, progressive=True)
        else:                                                # PNG : même format, optimisé
            img.save(sortie, 'PNG', optimize=True)
        return sortie.getvalue()
    except Exception as e:                                   # image illisible : on ne touche à rien
        logger.warning("Compression impossible : %s", e)
        return None


def compresser_fichier_sur_place(chemin_absolu):
    """
    Compresse un fichier du disque. Retourne (octets_avant, octets_apres) ; apres == avant si laissé tel quel.
    Écriture dans un fichier temporaire, vérification, puis remplacement atomique.
    """
    avant = os.path.getsize(chemin_absolu)
    extension = os.path.splitext(chemin_absolu)[1].lower()
    with open(chemin_absolu, 'rb') as f:
        nouveau = _compresser_octets(f.read(), extension)
    if not nouveau or len(nouveau) > avant * (1 - GAIN_MINI):    # pas assez de gain : original conservé
        return avant, avant
    tmp = chemin_absolu + '.tmp_compress'
    with open(tmp, 'wb') as f:
        f.write(nouveau)
    try:                                                     # vérification : le nouveau fichier doit se rouvrir
        from PIL import Image
        with Image.open(tmp) as verif:
            verif.load()
    except Exception:
        os.remove(tmp)
        return avant, avant
    st = os.stat(chemin_absolu)                              # date d'origine à conserver
    os.replace(tmp, chemin_absolu)                           # remplacement atomique
    os.utime(chemin_absolu, (st.st_atime, st.st_mtime))      # la date du fichier ne change pas (âge des orphelins/temp)
    return avant, len(nouveau)


def compresser_fichier_televerse(fichier):
    """
    Compresse un fichier téléversé (UploadedFile) avant enregistrement.
    Retourne un ContentFile du même nom, ou le fichier d'origine si ce n'est pas une grosse image.
    Ne lève jamais d'exception : en cas de souci le fichier original est enregistré tel quel.
    """
    try:
        nom = getattr(fichier, 'name', '') or ''
        ext = os.path.splitext(nom)[1].lower()
        if ext not in EXTENSIONS_IMAGES or getattr(fichier, 'size', 0) <= SEUIL_COMPRESSION:
            return fichier
        fichier.seek(0)
        donnees = fichier.read()
        nouveau = _compresser_octets(donnees, ext)
        fichier.seek(0)
        if nouveau and len(nouveau) < len(donnees) * (1 - GAIN_MINI):
            return ContentFile(nouveau, name=nom)            # même nom : l'extension ne change pas
    except Exception as e:
        logger.warning("Compression à l'upload ignorée : %s", e)
    return fichier


# ===================================================================
# ANALYSE (aucune modification)
# ===================================================================
def fichiers_references():
    """Ensemble des chemins relatifs de tous les fichiers référencés par un champ fichier/image en base."""
    refs = set()
    for modele in apps.get_models():
        champs = [c for c in modele._meta.get_fields() if isinstance(c, models.FileField)]
        for champ in champs:
            for valeur in modele.objects.exclude(**{champ.name: ''}).exclude(**{f'{champ.name}__isnull': True}) \
                    .values_list(champ.name, flat=True).iterator():
                if valeur:
                    refs.add(str(valeur).replace('\\', '/'))
    return refs


def analyser(heures_temp=24):
    """Retourne un dict décrivant ce qui peut être nettoyé (taille, nombre) sans rien modifier."""
    maintenant = time.time()
    limite_temp = maintenant - heures_temp * 3600
    etat = _lire_etat()
    res = {'total_media': 0, 'temp': {'n': 0, 'octets': 0}, 'compression': {'n': 0, 'octets': 0, 'par_dossier': {}},
           'orphelins': {'n': 0, 'octets': 0, 'exemples': []}, 'heures_temp': heures_temp}
    # taille totale de media
    for racine, _d, fichiers in os.walk(_racine()):
        for nom in fichiers:
            try:
                res['total_media'] += os.path.getsize(os.path.join(racine, nom))
            except OSError:
                pass
    # temporaires anciens
    for dossier in DOSSIERS_TEMP:
        for _abs, _rel, taille, mtime in _parcourir(dossier):
            if mtime < limite_temp:
                res['temp']['n'] += 1
                res['temp']['octets'] += taille
    # images à compresser
    for dossier in DOSSIERS_COMPRESSION:
        n = o = 0
        for _abs, rel, taille, _m in _parcourir(dossier):
            if rel.lower().endswith(EXTENSIONS_IMAGES) and taille > SEUIL_COMPRESSION and etat.get(rel) != taille:
                n += 1
                o += taille
        if n:
            res['compression']['par_dossier'][dossier] = {'n': n, 'octets': o}
            res['compression']['n'] += n
            res['compression']['octets'] += o
    # orphelins (fichiers sans enregistrement en base, de plus de 7 jours)
    refs = fichiers_references()
    limite_orph = maintenant - AGE_MINI_ORPHELIN_JOURS * 86400
    for dossier in DOSSIERS_ORPHELINS:
        for _abs, rel, taille, mtime in _parcourir(dossier):
            if rel not in refs and mtime < limite_orph:
                res['orphelins']['n'] += 1
                res['orphelins']['octets'] += taille
                if len(res['orphelins']['exemples']) < 8:
                    res['orphelins']['exemples'].append(rel)
    for cle in ('temp', 'compression', 'orphelins'):
        res[cle]['taille_txt'] = formater_taille(res[cle]['octets'])
    res['total_txt'] = formater_taille(res['total_media'])
    return res


# ===================================================================
# ACTIONS
# ===================================================================
def nettoyer_temp(heures=24):
    """Supprime les fichiers temporaires de plus de `heures` heures. Retourne (nombre, octets)."""
    limite = time.time() - heures * 3600
    n = o = 0
    for dossier in DOSSIERS_TEMP:
        for chemin, _rel, taille, mtime in _parcourir(dossier):
            if mtime < limite:
                try:
                    os.remove(chemin)
                    n += 1
                    o += taille
                except OSError as e:
                    logger.warning("Suppression impossible %s : %s", chemin, e)
    return n, o


def compresser_lot(budget_secondes=20, max_fichiers=60):
    """
    Compresse un lot d'images dans la limite d'un budget de temps (pour ne pas dépasser le délai du serveur web).
    Retourne {'traites', 'gagne', 'restants'}.
    """
    debut = time.time()
    etat = _lire_etat()
    traites = gagne = 0
    restants = 0
    for dossier in DOSSIERS_COMPRESSION:
        for chemin, rel, taille, _m in _parcourir(dossier):
            if not (rel.lower().endswith(EXTENSIONS_IMAGES) and taille > SEUIL_COMPRESSION and etat.get(rel) != taille):
                continue
            if traites >= max_fichiers or time.time() - debut > budget_secondes:
                restants += 1                                # sera traité au lot suivant
                continue
            try:
                avant, apres = compresser_fichier_sur_place(chemin)
            except Exception as e:                           # un fichier en erreur ne bloque pas le lot
                logger.warning("Échec compression %s : %s", chemin, e)
                avant = apres = taille
            etat[rel] = apres                                # mémorisé : ne sera plus retenté (même s'il reste gros)
            traites += 1
            gagne += avant - apres
    _ecrire_etat(etat)
    return {'traites': traites, 'gagne': gagne, 'restants': restants}


def supprimer_orphelins():
    """Supprime les fichiers orphelins de plus de 7 jours. Retourne (nombre, octets)."""
    refs = fichiers_references()
    limite = time.time() - AGE_MINI_ORPHELIN_JOURS * 86400
    n = o = 0
    for dossier in DOSSIERS_ORPHELINS:
        for chemin, rel, taille, mtime in _parcourir(dossier):
            if rel not in refs and mtime < limite:
                try:
                    os.remove(chemin)
                    n += 1
                    o += taille
                except OSError as e:
                    logger.warning("Suppression impossible %s : %s", chemin, e)
    return n, o
