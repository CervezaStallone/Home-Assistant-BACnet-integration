# Privacy policy — BACnet IP integration for Home Assistant

**[English](#english)** · **[Nederlands](#nederlands)** · **[Français](#français)** · **[Deutsch](#deutsch)**

Last updated: 2 November 2026. Applies to the opt-in usage statistics, available from version 1.0.51.

---

## English

### In short

The integration only sends data while **Share usage statistics** is ticked. It is unticked by default: you can tick it when you add a device, or later in the device's options, and untick it again at any time. Installations that existed before 1.0.51 are asked once, in Repairs. When it is on, Home Assistant sends a small report every 6 hours about your BACnet devices: manufacturer, model, firmware and a few counts. It never sends addresses, names or values. The reports help decide which devices to test and support.

### Who is responsible

I develop this integration as BRDC ([brdc.nl](https://brdc.nl)), which is the controller. Questions and requests: [support-ha-bacnet@brianrodriguez.nl](mailto:support-ha-bacnet@brianrodriguez.nl).

### What is sent

While at least one device has the option ticked, one report every 6 hours goes to `ha-bacnet.telemetry.brdc.nl`. Only ticked devices are included, and only once they have answered a poll.

| Field | Example | Meaning |
|---|---|---|
| `schema` | `1` | Report format version |
| `install_id` | `3f2b…` | A random ID the integration creates once. Not derived from your Home Assistant or your network |
| `integration_version` | `1.0.51` | Version of this integration |
| `ha_version` | `2026.10.1` | Version of Home Assistant |
| `vendor` | `Siemens` | The device's `vendorName` |
| `model` | `PXC200-E.D` | The device's `modelName` |
| `firmware` | `V6.00.338` | The device's `firmwareRevision` |
| `connection` | `direct` | `direct`, or `foreign_device` when connected through a BBMD |
| `cov` | `true` | Whether at least one COV subscription works |
| `rpm` | `true` | Whether the device accepts ReadPropertyMultiple |
| `objects` | `{"0": 12, "2": 40}` | Number of imported objects per BACnet object type |

**Never sent:** IP or BACnet addresses, device instance numbers, object or device names, descriptions, values, or anything else about your Home Assistant setup.

### What the server adds

- The **country** your report came from (a two-letter code). It is looked up in a local database on my own server; no third party is contacted.
- The **date** the report arrived (no time of day), and the dates an installation and a device model were first and last seen.
- A **marker** that your installation is currently active, used only to count how many installations are active right now. It is stored securely and separately from your installation ID, holds no time history, and is deleted automatically within 8 hours of your latest report (26 hours for versions that report once a day).

### Your IP address

Your IP address is used only while your report is received: to look up your country (in a local database, no third party) and for rate limiting. It is never stored. Rate limiting uses a keyed hash of your IP address, not the address itself, which is deleted automatically within one hour. The web server for this address keeps no access logs.

### Why, and on what basis

To learn which BACnet devices and object types are in use, so testing and support go where they matter. The only thing that ever becomes public is a device's manufacturer, model and firmware in the [tested devices](README.md#tested-devices) list, after I have checked it. The legal basis is my legitimate interest in knowing which devices to support (GDPR art. 6(1)(f)): the data is minimal, contains no names, addresses or values, and you can object at any time by unticking the option.

### Pseudonymous, not anonymous

I cannot see who you are. But the installation ID stays the same, so a report could in theory be linked to a site, for example through a rare combination of device and country. That is why I treat the reports as personal data.

### How long

Reports are kept indefinitely, to follow device support over time.

### Where

On servers in the EU, run by a hosting provider that processes the data on my behalf. No other parties receive it.

### Stopping, access and deletion

- **Stop:** untick the option in each device's options (**Settings → Devices & services → BACnet IP → Configure**). No further reports are sent.
- **Access or deletion:** I do not know which installation ID is yours, so I cannot find your data on my own. Send me your installation ID and I will send you the stored reports or delete all of them. Deletion removes everything stored under that ID, which is what my statistics are built from. A manufacturer, model and firmware that is already in the public [tested devices](README.md#tested-devices) list stays there, as does the server's list of known models (when a model was first and last seen): neither contains your installation ID. You find the ID in your Home Assistant configuration folder, in the file `.storage/bacnet.telemetry`, under `install_id`. Do not post it in a public GitHub issue. The active marker is not part of a deletion; it expires on its own.
- **Complaints:** you can contact the data protection authority in your country. In the Netherlands that is the Autoriteit Persoonsgegevens.

### Changes

Changes to this policy are made in this file and are visible in its history on GitHub. New kinds of data are only collected after this policy has been updated.

---

## Nederlands

### In het kort

De integratie stuurt alleen gegevens zolang **Gebruiksstatistieken delen** is aangevinkt. Het staat standaard uit: je kunt het aanvinken bij het toevoegen van een apparaat, of later in de opties van het apparaat, en het op elk moment weer uitvinken. Installaties van vóór 1.0.51 krijgen één keer de vraag, in Reparaties. Staat het aan, dan stuurt Home Assistant elke 6 uur een klein rapport over je BACnet-apparaten: fabrikant, model, firmware en een paar aantallen. Nooit adressen, namen of waarden. De rapporten helpen bepalen welke apparaten getest en ondersteund worden.

### Wie is verantwoordelijk

Ik ontwikkel deze integratie als BRDC ([brdc.nl](https://brdc.nl)), en BRDC is verwerkingsverantwoordelijke. Vragen en verzoeken: [support-ha-bacnet@brianrodriguez.nl](mailto:support-ha-bacnet@brianrodriguez.nl).

### Wat er verstuurd wordt

Zolang bij minstens één apparaat de optie aan staat, gaat er elke 6 uur één rapport naar `ha-bacnet.telemetry.brdc.nl`. Alleen aangevinkte apparaten gaan mee, en pas als ze op een poll hebben geantwoord.

| Veld | Voorbeeld | Betekenis |
|---|---|---|
| `schema` | `1` | Versie van het rapportformaat |
| `install_id` | `3f2b…` | Een willekeurige ID die de integratie één keer aanmaakt. Niet afgeleid van je Home Assistant of je netwerk |
| `integration_version` | `1.0.51` | Versie van deze integratie |
| `ha_version` | `2026.10.1` | Versie van Home Assistant |
| `vendor` | `Siemens` | De `vendorName` van het apparaat |
| `model` | `PXC200-E.D` | De `modelName` van het apparaat |
| `firmware` | `V6.00.338` | De `firmwareRevision` van het apparaat |
| `connection` | `direct` | `direct`, of `foreign_device` bij een verbinding via een BBMD |
| `cov` | `true` | Of minstens één COV-abonnement werkt |
| `rpm` | `true` | Of het apparaat ReadPropertyMultiple accepteert |
| `objects` | `{"0": 12, "2": 40}` | Aantal geïmporteerde objecten per BACnet-objecttype |

**Nooit verstuurd:** IP- of BACnet-adressen, device instance-nummers, object- of apparaatnamen, beschrijvingen, waarden, of iets anders over je Home Assistant-installatie.

### Wat de server toevoegt

- Het **land** waar je rapport vandaan kwam (een code van twee letters). Dat wordt opgezocht in een lokale database op mijn eigen server; er wordt geen derde partij benaderd.
- De **datum** waarop het rapport binnenkwam (zonder tijdstip), en de datums waarop een installatie en een apparaatmodel voor het eerst en het laatst gezien zijn.
- Een **marker** dat je installatie nu actief is, alleen gebruikt om te tellen hoeveel installaties op dit moment actief zijn. Die wordt veilig en los van je installatie-ID opgeslagen, bevat geen tijdgeschiedenis en wordt automatisch verwijderd binnen 8 uur na je laatste rapport (26 uur voor versies die één keer per dag rapporteren).

### Je IP-adres

Je IP-adres wordt alleen gebruikt tijdens het ontvangen van je rapport: om je land op te zoeken (in een lokale database, geen derde partij) en voor rate limiting. Het wordt nooit opgeslagen. Voor rate limiting gebruik ik een beveiligde hash van je IP-adres, niet het adres zelf, die binnen een uur automatisch wordt verwijderd. De webserver voor dit adres houdt geen toegangslogs bij.

### Waarom, en op welke grond

Om te weten welke BACnet-apparaten en objecttypes in gebruik zijn, zodat testen en ondersteuning gaan naar waar het telt. Het enige dat ooit openbaar wordt, is de fabrikant, het model en de firmware van een apparaat in de lijst met [geteste apparaten](README.md#tested-devices), nadat ik die heb gecontroleerd. De grondslag is mijn gerechtvaardigd belang om te weten welke apparaten ik moet ondersteunen (AVG art. 6 lid 1 onder f): de gegevens zijn minimaal, bevatten geen namen, adressen of waarden, en je kunt op elk moment bezwaar maken door de optie uit te vinken.

### Pseudoniem, niet anoniem

Ik kan niet zien wie je bent. Maar de installatie-ID blijft hetzelfde, dus een rapport zou in theorie aan een locatie gekoppeld kunnen worden, bijvoorbeeld via een zeldzame combinatie van apparaat en land. Daarom behandel ik de rapporten als persoonsgegevens.

### Hoe lang

Rapporten worden onbeperkt bewaard, om de ondersteuning van apparaten door de tijd te volgen.

### Waar

Op servers in de EU, beheerd door een hostingpartij die de gegevens in mijn opdracht verwerkt. Geen andere partijen ontvangen ze.

### Stoppen, inzage en verwijderen

- **Stoppen:** vink de optie uit in de opties van elk apparaat (**Instellingen → Apparaten en diensten → BACnet IP → Configureren**). Er worden dan geen rapporten meer verstuurd.
- **Inzage of verwijderen:** ik weet niet welke installatie-ID van jou is, dus ik kan je gegevens niet zelf vinden. Stuur me je installatie-ID en ik stuur je de opgeslagen rapporten of verwijder ze allemaal. Verwijderen wist alles wat onder die ID is opgeslagen, en daarop zijn mijn statistieken gebaseerd. Een fabrikant, model en firmware die al in de openbare lijst met [geteste apparaten](README.md#tested-devices) staan, blijven daar staan, net als de lijst met bekende modellen op de server (wanneer een model voor het eerst en het laatst gezien is): geen van beide bevat je installatie-ID. Je vindt de ID in je Home Assistant-configuratiemap, in het bestand `.storage/bacnet.telemetry`, onder `install_id`. Zet hem niet in een openbaar GitHub-issue. De actief-marker valt niet onder verwijderen; die verloopt vanzelf.
- **Klachten:** je kunt terecht bij de privacytoezichthouder in je land. In Nederland is dat de Autoriteit Persoonsgegevens.

### Wijzigingen

Wijzigingen in deze verklaring gebeuren in dit bestand en zijn zichtbaar in de geschiedenis op GitHub. Nieuwe soorten gegevens worden pas verzameld nadat deze verklaring is bijgewerkt.

---

## Français

### En bref

L'intégration n'envoie des données que tant que l'option **Share usage statistics** est cochée. Elle est décochée par défaut : vous pouvez la cocher à l'ajout d'un appareil, ou plus tard dans les options de l'appareil, et la décocher à tout moment. Les installations antérieures à la version 1.0.51 reçoivent la question une seule fois, dans les Réparations. Quand elle est activée, Home Assistant envoie toutes les 6 heures un petit rapport sur vos appareils BACnet : fabricant, modèle, micrologiciel et quelques nombres. Jamais d'adresses, de noms ni de valeurs. Les rapports aident à décider quels appareils tester et prendre en charge.

### Responsable du traitement

Je développe cette intégration sous le nom BRDC ([brdc.nl](https://brdc.nl)), qui est le responsable du traitement. Questions et demandes : [support-ha-bacnet@brianrodriguez.nl](mailto:support-ha-bacnet@brianrodriguez.nl).

### Ce qui est envoyé

Tant qu'au moins un appareil a l'option cochée, un rapport part toutes les 6 heures vers `ha-bacnet.telemetry.brdc.nl`. Seuls les appareils cochés sont inclus, et seulement après avoir répondu à une interrogation.

| Champ | Exemple | Signification |
|---|---|---|
| `schema` | `1` | Version du format de rapport |
| `install_id` | `3f2b…` | Un identifiant aléatoire créé une seule fois par l'intégration. Il n'est dérivé ni de votre Home Assistant ni de votre réseau |
| `integration_version` | `1.0.51` | Version de cette intégration |
| `ha_version` | `2026.10.1` | Version de Home Assistant |
| `vendor` | `Siemens` | Le `vendorName` de l'appareil |
| `model` | `PXC200-E.D` | Le `modelName` de l'appareil |
| `firmware` | `V6.00.338` | Le `firmwareRevision` de l'appareil |
| `connection` | `direct` | `direct`, ou `foreign_device` en cas de connexion par un BBMD |
| `cov` | `true` | Si au moins un abonnement COV fonctionne |
| `rpm` | `true` | Si l'appareil accepte ReadPropertyMultiple |
| `objects` | `{"0": 12, "2": 40}` | Nombre d'objets importés par type d'objet BACnet |

**Jamais envoyé :** adresses IP ou BACnet, numéros d'instance d'appareil, noms d'objets ou d'appareils, descriptions, valeurs, ni quoi que ce soit d'autre sur votre installation Home Assistant.

### Ce que le serveur ajoute

- Le **pays** d'où venait votre rapport (un code à deux lettres). Il est recherché dans une base de données locale sur mon propre serveur ; aucun tiers n'est contacté.
- La **date** d'arrivée du rapport (sans l'heure), et les dates auxquelles une installation et un modèle d'appareil ont été vus pour la première et la dernière fois.
- Un **marqueur** indiquant que votre installation est actuellement active, utilisé uniquement pour compter les installations actives à un instant donné. Il est conservé de façon sécurisée, séparément de votre identifiant d'installation, ne contient aucun historique et est supprimé automatiquement dans les 8 heures suivant votre dernier rapport (26 heures pour les versions qui envoient un rapport par jour).

### Votre adresse IP

Votre adresse IP n'est utilisée que pendant la réception de votre rapport : pour rechercher votre pays (dans une base de données locale, sans tiers) et pour la limitation du débit. Elle n'est jamais enregistrée. La limitation du débit utilise une empreinte à clé de votre adresse IP, et non l'adresse elle-même, supprimée automatiquement dans l'heure. Le serveur web de cette adresse ne tient pas de journaux d'accès.

### Pourquoi, et sur quelle base

Pour savoir quels appareils et types d'objets BACnet sont utilisés, afin que les tests et l'assistance portent sur ce qui compte. La seule chose qui devient publique est le fabricant, le modèle et le micrologiciel d'un appareil dans la liste des [appareils testés](README.md#tested-devices), après vérification de ma part. La base légale est mon intérêt légitime à savoir quels appareils prendre en charge (RGPD art. 6, paragraphe 1, point f) : les données sont minimales, ne contiennent ni noms, ni adresses, ni valeurs, et vous pouvez vous y opposer à tout moment en décochant l'option.

### Pseudonyme, pas anonyme

Je ne peux pas voir qui vous êtes. Mais l'identifiant d'installation reste le même, de sorte qu'un rapport pourrait en théorie être relié à un site, par exemple par une combinaison rare d'appareil et de pays. C'est pourquoi je traite les rapports comme des données personnelles.

### Durée de conservation

Les rapports sont conservés sans limite de durée, pour suivre la prise en charge des appareils dans le temps.

### Où

Sur des serveurs situés dans l'UE, gérés par un hébergeur qui traite les données pour mon compte. Aucun autre tiers ne les reçoit.

### Arrêt, accès et suppression

- **Arrêter :** décochez l'option dans les options de chaque appareil (**Paramètres → Appareils et services → BACnet IP → Configurer**). Plus aucun rapport n'est envoyé.
- **Accès ou suppression :** je ne sais pas quel identifiant d'installation est le vôtre, je ne peux donc pas retrouver vos données par moi-même. Envoyez-moi votre identifiant d'installation et je vous enverrai les rapports enregistrés ou les supprimerai tous. La suppression efface tout ce qui est enregistré sous cet identifiant, et c'est à partir de cela que mes statistiques sont établies. Un fabricant, un modèle et un micrologiciel déjà présents dans la liste publique des [appareils testés](README.md#tested-devices) y restent, de même que la liste des modèles connus sur le serveur (date à laquelle un modèle a été vu pour la première et la dernière fois) : aucune des deux ne contient votre identifiant d'installation. Vous trouverez l'identifiant dans votre dossier de configuration Home Assistant, dans le fichier `.storage/bacnet.telemetry`, sous `install_id`. Ne le publiez pas dans un ticket GitHub public. Le marqueur d'activité ne fait pas partie d'une suppression ; il expire de lui-même.
- **Réclamations :** vous pouvez vous adresser à l'autorité de protection des données de votre pays. Aux Pays-Bas, il s'agit de l'Autoriteit Persoonsgegevens.

### Modifications

Les modifications de cette politique sont apportées dans ce fichier et sont visibles dans son historique sur GitHub. De nouvelles catégories de données ne sont collectées qu'après la mise à jour de cette politique.

---

## Deutsch

### Kurz gefasst

Die Integration sendet nur Daten, solange **Share usage statistics** angehakt ist. Standardmäßig ist es nicht angehakt: Sie können es beim Hinzufügen eines Geräts oder später in den Optionen des Geräts anhaken und jederzeit wieder abwählen. Installationen aus der Zeit vor 1.0.51 werden einmal gefragt, unter Reparaturen. Ist es eingeschaltet, sendet Home Assistant alle 6 Stunden einen kleinen Bericht über Ihre BACnet-Geräte: Hersteller, Modell, Firmware und einige Anzahlen. Niemals Adressen, Namen oder Werte. Die Berichte helfen zu entscheiden, welche Geräte getestet und unterstützt werden.

### Verantwortlicher

Ich entwickle diese Integration als BRDC ([brdc.nl](https://brdc.nl)); BRDC ist der Verantwortliche. Fragen und Anfragen: [support-ha-bacnet@brianrodriguez.nl](mailto:support-ha-bacnet@brianrodriguez.nl).

### Was gesendet wird

Solange bei mindestens einem Gerät die Option angehakt ist, geht alle 6 Stunden ein Bericht an `ha-bacnet.telemetry.brdc.nl`. Nur angehakte Geräte sind enthalten, und erst nachdem sie auf eine Abfrage geantwortet haben.

| Feld | Beispiel | Bedeutung |
|---|---|---|
| `schema` | `1` | Version des Berichtsformats |
| `install_id` | `3f2b…` | Eine zufällige ID, die die Integration einmal erzeugt. Nicht aus Ihrem Home Assistant oder Ihrem Netzwerk abgeleitet |
| `integration_version` | `1.0.51` | Version dieser Integration |
| `ha_version` | `2026.10.1` | Version von Home Assistant |
| `vendor` | `Siemens` | Der `vendorName` des Geräts |
| `model` | `PXC200-E.D` | Der `modelName` des Geräts |
| `firmware` | `V6.00.338` | Die `firmwareRevision` des Geräts |
| `connection` | `direct` | `direct`, oder `foreign_device` bei Verbindung über ein BBMD |
| `cov` | `true` | Ob mindestens ein COV-Abonnement funktioniert |
| `rpm` | `true` | Ob das Gerät ReadPropertyMultiple akzeptiert |
| `objects` | `{"0": 12, "2": 40}` | Anzahl importierter Objekte je BACnet-Objekttyp |

**Niemals gesendet:** IP- oder BACnet-Adressen, Geräteinstanznummern, Objekt- oder Gerätenamen, Beschreibungen, Werte oder sonst etwas über Ihre Home-Assistant-Installation.

### Was der Server ergänzt

- Das **Land**, aus dem Ihr Bericht kam (ein zweistelliger Code). Es wird in einer lokalen Datenbank auf meinem eigenen Server nachgeschlagen; kein Dritter wird kontaktiert.
- Das **Datum**, an dem der Bericht eintraf (ohne Uhrzeit), sowie die Daten, an denen eine Installation und ein Gerätemodell zuerst und zuletzt gesehen wurden.
- Eine **Markierung**, dass Ihre Installation derzeit aktiv ist, nur um zu zählen, wie viele Installationen gerade aktiv sind. Sie wird sicher und getrennt von Ihrer Installations-ID gespeichert, enthält keinen Zeitverlauf und wird innerhalb von 8 Stunden nach Ihrem letzten Bericht automatisch gelöscht (26 Stunden bei Versionen, die einmal täglich berichten).

### Ihre IP-Adresse

Ihre IP-Adresse wird nur während des Empfangs Ihres Berichts verwendet: um Ihr Land nachzuschlagen (in einer lokalen Datenbank, ohne Dritte) und zur Ratenbegrenzung. Sie wird nie gespeichert. Die Ratenbegrenzung nutzt einen schlüsselbasierten Hash Ihrer IP-Adresse, nicht die Adresse selbst; er wird innerhalb einer Stunde automatisch gelöscht. Der Webserver für diese Adresse führt keine Zugriffsprotokolle.

### Zweck und Rechtsgrundlage

Um zu erfahren, welche BACnet-Geräte und Objekttypen im Einsatz sind, damit Tests und Unterstützung dort ansetzen, wo es zählt. Öffentlich werden ausschließlich Hersteller, Modell und Firmware eines Geräts in der Liste der [getesteten Geräte](README.md#tested-devices), nachdem ich sie geprüft habe. Rechtsgrundlage ist mein berechtigtes Interesse zu wissen, welche Geräte ich unterstützen soll (Art. 6 Abs. 1 lit. f DSGVO): Die Daten sind minimal, enthalten keine Namen, Adressen oder Werte, und Sie können jederzeit widersprechen, indem Sie die Option abwählen.

### Pseudonym, nicht anonym

Ich kann nicht sehen, wer Sie sind. Die Installations-ID bleibt aber gleich, sodass ein Bericht theoretisch mit einem Standort verknüpft werden könnte, etwa durch eine seltene Kombination aus Gerät und Land. Deshalb behandle ich die Berichte als personenbezogene Daten.

### Speicherdauer

Die Berichte werden unbefristet gespeichert, um die Geräteunterstützung über die Zeit zu verfolgen.

### Speicherort

Auf Servern in der EU, betrieben von einem Hosting-Anbieter, der die Daten in meinem Auftrag verarbeitet. Keine weiteren Empfänger.

### Beenden, Auskunft und Löschung

- **Beenden:** Wählen Sie die Option in den Optionen jedes Geräts ab (**Einstellungen → Geräte & Dienste → BACnet IP → Konfigurieren**). Es werden dann keine Berichte mehr gesendet.
- **Auskunft oder Löschung:** Ich weiß nicht, welche Installations-ID Ihre ist, und kann Ihre Daten daher nicht selbst finden. Senden Sie mir Ihre Installations-ID, und ich schicke Ihnen die gespeicherten Berichte oder lösche sie alle. Die Löschung entfernt alles, was unter dieser ID gespeichert ist; daraus werden meine Statistiken erstellt. Hersteller, Modell und Firmware, die bereits in der öffentlichen Liste der [getesteten Geräte](README.md#tested-devices) stehen, bleiben dort, ebenso die Liste bekannter Modelle auf dem Server (wann ein Modell zuerst und zuletzt gesehen wurde): Keine von beiden enthält Ihre Installations-ID. Sie finden die ID in Ihrem Home-Assistant-Konfigurationsordner, in der Datei `.storage/bacnet.telemetry`, unter `install_id`. Veröffentlichen Sie sie nicht in einem öffentlichen GitHub-Issue. Die Aktiv-Markierung ist nicht Teil einer Löschung; sie läuft von selbst ab.
- **Beschwerden:** Sie können sich an die Datenschutzaufsichtsbehörde in Ihrem Land wenden. In den Niederlanden ist das die Autoriteit Persoonsgegevens.

### Änderungen

Änderungen an dieser Erklärung erfolgen in dieser Datei und sind in ihrem Verlauf auf GitHub sichtbar. Neue Arten von Daten werden erst erhoben, nachdem diese Erklärung aktualisiert wurde.
